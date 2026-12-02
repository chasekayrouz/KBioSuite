"""Data model of Local BLAST Search. Standard library only; no other ``kblast`` import.

Ported from the reference implementation (Swift paths are relative to its repository root):

- ``reference Models.swift:3-144``: molecules, roles, programs, output modes, name
  templates, provenance, sequence records, manifests, datasets, inputs and save requests.
- ``reference ProcessRunner.swift:166-242``: search settings and their arguments.
- ``reference Engine.swift:48-69``: the search request.
- ``reference Results.swift:39-61``: hit sorts and result scopes.
- ``reference Exports.swift:3-125,238-253``: row semantics, export fields, delimited
  options and export formats.
- ``reference Support.swift:4-25``: the user-facing error and the cancellation token.

Three kinds of JSON appear here and must not be mixed up:

- *Item format* (on disk, camelCase, schema 1): ``Manifest.to_json`` and
  ``Provenance.to_json``. Null fields are omitted. Parity with the reference compares parsed
  JSON, never bytes.
- *Preferences* (on disk, snake_case, schema 1): ``Preferences.to_json``.
- *Wire* (loopback API, snake_case): every other ``to_json``/``from_json``/``summary``. The
  route contract is the module docstring of ``kblast.local.routes``.

Numbers are validated with ``finite_number``, which accepts exactly what the reference's
``Double(String)`` accepts, not what Python's ``float`` accepts.
"""

import json
import math
import os
import re
import threading
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------------ identifiers

# Internal sequence identifiers are ``kb1``, ``kb2``, ... in import order. They are the only
# identifiers BLAST+ ever sees; display names never reach an engine command line.
SEQUENCE_ID_PREFIX = "kb"
# BLAST+ reports local identifiers with this prefix in some output paths; it is removed
# before any lookup (``reference Results.swift:105-107``).
LOCAL_ID_PREFIX = "lcl|"
UUID_PATTERN = re.compile(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}")


def sequence_id(ordinal: int) -> str:
    """Internal identifier of the 1-based ``ordinal``-th sequence of an import."""
    return f"{SEQUENCE_ID_PREFIX}{ordinal}"


def strip_local_prefix(identifier: str) -> str:
    """Remove one leading ``lcl|`` from an identifier reported by BLAST+."""
    return identifier.removeprefix(LOCAL_ID_PREFIX)


def new_uuid() -> str:
    """A random identifier in the canonical uppercase form used for items and workspaces."""
    return str(uuid.uuid4()).upper()


def is_uuid(text: object) -> bool:
    """True only for the canonical uppercase form (no braces, URNs or lowercase)."""
    return isinstance(text, str) and UUID_PATTERN.fullmatch(text) is not None


def utc_now() -> str:
    """Current time as ISO-8601 UTC with millisecond precision, for example
    ``2026-11-25T18:04:05.123Z`` (the form JavaScript's ``toISOString`` writes)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ----------------------------------------------------------------------- on-disk names

SAVED_QUERIES = "Saved Queries"
SAVED_DATABASES = "Saved Databases"
STAGING = "Staging"
JOBS = "Jobs"
MANIFEST_NAME = "manifest.json"
FASTA_NAME = "sequences.fa"
INDEX_NAME = "sequences.sqlite"
DATABASE_NAME = "db"  # BLAST database path prefix inside an item: ``db.pin``, ``db.nsq``, ...
ANNOTATIONS_NAME = "annotations"  # retained ``source-<n>.gbk.gz`` copies (databases only)
PREFERENCES_NAME = "preferences.json"
INSTANCE_LOCK_NAME = ".instance.lock"
# Workspace ownership (``reference Storage.swift:10-35``).
OWNER_NAME = "owner"
OWNER_MARKER = "Kblast.local.workspace.v1"
LEASE_NAME = "lease"
# Recorded partial exports beside a destination (``reference Storage.swift:96-122``).
PARTIAL_PREFIX = ".Kblast-"
PARTIAL_SUFFIX = ".partial"
PARTIAL_RECORD_PREFIX = "export-"  # ``export-<UUID>.json`` inside the owning workspace
# Files of one search job workspace (``reference Engine.swift:27-28,213-262``).
RESULT_ARCHIVE_NAME = "result.asn"
RESULT_INDEX_NAME = "results.sqlite"
ENGINE_TABULAR_NAME = "engine.tsv"
SUBJECT_LINK_NAME = "subject-db"
MANIFEST_SCHEMA = 1
PREFERENCES_SCHEMA = 1

# ------------------------------------------------------------------- pages and limits

HIT_PAGE_SIZE = 50
QUERY_PAGE_SIZE = 200
ALIGNMENT_COLUMNS = 600
SEQUENCE_PAGE_SIZE = 100
PREVIEW_RESIDUES = 10_000
PREVIEW_NAMES = 3
# Request-body ceiling of the paste-bearing routes; every other route keeps Kblast's 2 MiB.
PASTE_REQUEST_BYTES = 64 * 1024 * 1024
# Lower bounds of the overview score bands, in bits; below the first is the lowest band.
SCORE_BAND_BITS = (40, 50, 80, 200)

# ---------------------------------------------------------------- errors, cancellation


class LocalError(Exception):
    """A failure the user can act on: one sentence plus optional copyable technical detail.

    ``status`` is the HTTP status the route layer answers with; subclasses add a payload
    member named after the situation (see ``to_json``).
    """

    status = 400

    def __init__(self, message: str, details: str | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or None

    def __str__(self) -> str:
        return self.message

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.message}
        if self.details:
            body["details"] = self.details
        return body


class NotFound(LocalError):
    """A saved item, sequence or hit that does not exist (HTTP 404)."""

    status = 404


class Busy(LocalError):
    """Another Local operation is running (HTTP 409, member ``busy``)."""

    status = 409

    def __init__(self, operation_id: str, kind: str, stage: str):
        super().__init__("Another Local BLAST operation is running. Wait for it or cancel it.")
        self.operation_id, self.kind, self.stage = operation_id, str(kind), stage

    def to_json(self) -> dict[str, Any]:
        busy = {"operation_id": self.operation_id, "kind": self.kind, "stage": self.stage}
        return {**super().to_json(), "busy": busy}


class NameConflict(LocalError):
    """A Library name is already used in the same role (HTTP 409, member ``conflict``).

    ``in_use`` tells the page that Replace is impossible until the current result is
    dismissed. A rename never offers Replace.
    """

    status = 409

    def __init__(self, role: str, item_id: str, name: str, in_use: bool, message: str = ""):
        default = f"A saved item named “{name}” already exists. Choose Replace or another name."
        super().__init__(message or default)
        self.role, self.item_id, self.name, self.in_use = str(role), item_id, name, in_use

    def to_json(self) -> dict[str, Any]:
        conflict = {
            "role": self.role, "id": self.item_id, "name": self.name, "in_use": self.in_use,
        }
        return {**super().to_json(), "conflict": conflict}


class ItemInUse(LocalError):
    """The running operation or the current result uses the item (HTTP 409, ``pinned``)."""

    status = 409

    def __init__(self, item_id: str, name: str = ""):
        super().__init__(
            "This saved item is used by the running operation or current result. "
            "Dismiss the result first."
        )
        self.item_id, self.name = item_id, name

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "pinned": {"id": self.item_id, "name": self.name}}


class HoldsResult(LocalError):
    """A current result blocks the request (HTTP 409, member ``holds_result``).

    ``discardable`` is true when the same request succeeds once it carries
    ``"discard_current": true`` (a new search); false when the result must be dismissed
    first (changing the BLAST+ toolchain).
    """

    status = 409

    def __init__(self, result_id: str, discardable: bool):
        super().__init__(
            "The current result and its unsaved inputs will be discarded. "
            "Export anything you want to keep first."
            if discardable
            else "Dismiss the current result before changing the BLAST+ used for its exports."
        )
        self.result_id, self.discardable = result_id, discardable

    def to_json(self) -> dict[str, Any]:
        holds = {"id": self.result_id, "discardable": self.discardable}
        return {**super().to_json(), "holds_result": holds}


class ResultExpired(LocalError):
    """The addressed result was dismissed or replaced (HTTP 410, member ``expired``)."""

    status = 410

    def __init__(self, result_id: str):
        super().__init__("This result is no longer available. It was dismissed or replaced.")
        self.result_id = result_id

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "expired": {"result": self.result_id}}


class Cancelled(Exception):
    """Raised by ``Cancellation.check``. Deliberately not a ``LocalError``: code that wraps
    errors with context (``except LocalError``) must let a cancellation pass unchanged."""

    def __init__(self) -> None:
        super().__init__("The operation was cancelled.")


class Cancellation:
    """Thread-safe, idempotent cancellation token shared by one operation's stages."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled()


# ------------------------------------------------------------------- text and numbers

# Characters the reference's ``Character.isNewline`` accepts. Each is its own grapheme
# cluster, so a per-code-point test is exact.
NEWLINES = frozenset("\n\x0b\x0c\r\x85  ")
_LINE_BREAK_OR_NUL = re.compile("[" + "".join(sorted(NEWLINES)) + "\0]")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_HEXADECIMAL = re.compile(
    r"[+-]?0x(?:[0-9A-Fa-f]+(?:\.[0-9A-Fa-f]*)?|\.[0-9A-Fa-f]+)(?:[pP][+-]?[0-9]+)?"
)


def is_single_line(text: str) -> bool:
    """True when ``text`` holds no newline character (``NEWLINES``) and no NUL."""
    return _LINE_BREAK_OR_NUL.search(text) is None


def finite_number(text: object) -> float | None:
    """The finite value of ``text`` under the reference's ``Double(String)`` grammar, else
    ``None``.

    Accepted: an optional sign, then decimal digits with an optional point on either side
    (``5``, ``5.``, ``.5``) and an optional ``e``/``E`` exponent, or a hexadecimal
    significand after a lowercase ``0x`` with an optional ``p``/``P`` exponent. ASCII digits
    only; no whitespace, underscores or digit separators. Infinity, NaN and values that
    overflow are not finite and give ``None``. One deliberate difference: a NUL inside the
    text is rejected (the reference stops parsing at it), so a setting can never carry one
    into an argument list.
    """
    if not isinstance(text, str):
        return None
    try:
        if (text.isascii() and text.isdigit()) or _DECIMAL.fullmatch(text):
            value = float(text)
        elif _HEXADECIMAL.fullmatch(text):
            value = float.fromhex(text)
        else:
            return None
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _object(data: object, what: str, allowed: Collection[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise LocalError(f"{what} must be a JSON object.")
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise LocalError(f"{what} has an unknown field: {unknown[0]}.")
    return data


def _string(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise LocalError(f"{what} must be text.")
    return value


def _integer(value: object, what: str) -> int:
    if type(value) is not int:
        raise LocalError(f"{what} must be a whole number.")
    return value


def _member(enum: type[StrEnum], value: object) -> Any:
    if not isinstance(value, str):
        return None
    try:
        return enum(value)
    except ValueError:
        return None


def _choice(enum: type[StrEnum], value: object, what: str) -> Any:
    member = _member(enum, value)
    if member is None:
        choices = ", ".join(m.value for m in enum)
        raise LocalError(f"{what} must be one of: {choices}.")
    return member


def absolute_path(value: object, what: str) -> Path:
    """A typed or picked path: text, absolute, without NUL. Never expanded or resolved."""
    if not isinstance(value, str) or not value or "\0" in value or not os.path.isabs(value):
        raise LocalError(f"{what} must be an absolute path.")
    return Path(value)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace ``path`` atomically (temporary sibling, then rename), owner-only, no fsync:
    callers that need durability sync the directory tree themselves."""
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temporary = path.with_name(f".{path.name}.{new_uuid()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------------------ enums


class Molecule(StrEnum):
    NUCLEOTIDE = "nucleotide"
    PROTEIN = "protein"

    @property
    def db_type(self) -> str:
        """``makeblastdb -dbtype`` value."""
        return "prot" if self is Molecule.PROTEIN else "nucl"

    @property
    def unit(self) -> str:
        """Native coordinate unit: ``aa`` or ``nt``."""
        return "aa" if self is Molecule.PROTEIN else "nt"

    @property
    def label(self) -> str:
        if self is Molecule.PROTEIN:
            return "Protein · GenBank CDS proteins"
        return "Nucleotide · whole GenBank records"


class Role(StrEnum):
    QUERY = "query"
    DATABASE = "database"

    @property
    def folder(self) -> str:
        return SAVED_QUERIES if self is Role.QUERY else SAVED_DATABASES


class Program(StrEnum):
    BLASTN = "blastn"
    BLASTP = "blastp"
    BLASTX = "blastx"
    TBLASTN = "tblastn"
    TBLASTX = "tblastx"

    @property
    def query(self) -> Molecule:
        protein = self in (Program.BLASTP, Program.TBLASTN)
        return Molecule.PROTEIN if protein else Molecule.NUCLEOTIDE

    @property
    def subject(self) -> Molecule:
        protein = self in (Program.BLASTP, Program.BLASTX)
        return Molecule.PROTEIN if protein else Molecule.NUCLEOTIDE

    @property
    def default_task(self) -> str:
        """Documented default task; the toolchain reports the installed one."""
        return "megablast" if self is Program.BLASTN else self.value

    @property
    def has_gaps(self) -> bool:
        return self is not Program.TBLASTX

    @property
    def has_strand(self) -> bool:
        return self.query is Molecule.NUCLEOTIDE

    @property
    def query_step(self) -> int:
        """Query coordinates advanced per aligned residue: 3 when the query is translated
        (app target ``ResultsView.swift:155-157``)."""
        return 3 if self in (Program.BLASTX, Program.TBLASTX) else 1

    @property
    def subject_step(self) -> int:
        """Subject coordinates advanced per aligned residue: 3 when the subject is translated
        (app target ``ResultsView.swift:158-160``)."""
        return 3 if self in (Program.TBLASTN, Program.TBLASTX) else 1


class OutputMode(StrEnum):
    TABLE = "table"
    ALIGNMENTS = "alignments"
    OVERVIEW = "overview"
    CSV = "csv"

    @property
    def label(self) -> str:
        return {
            OutputMode.TABLE: "Table only",
            OutputMode.ALIGNMENTS: "Table + alignments",
            OutputMode.OVERVIEW: "Table + alignments + overview",
            OutputMode.CSV: "CSV-only",
        }[self]

    @property
    def has_alignments(self) -> bool:
        return self in (OutputMode.ALIGNMENTS, OutputMode.OVERVIEW)


DEFAULT_MODE = OutputMode.ALIGNMENTS

# --------------------------------------------------------------------- name templates

PROTEIN_NAME_FIELDS = (
    "gene", "product", "locus_tag", "protein_id", "record identifier", "CDS coordinates",
)
NUCLEOTIDE_NAME_FIELDS = ("record name", "accession", "description")
DEFAULT_DELIMITER = " | "


@dataclass(frozen=True)
class NameTemplate:
    """Ordered GenBank fields joined into a sequence display name."""

    fields: tuple[str, ...]
    delimiter: str = DEFAULT_DELIMITER

    @classmethod
    def default(cls, molecule: Molecule) -> NameTemplate:
        if molecule is Molecule.PROTEIN:
            return cls(("gene", "product", "locus_tag"))
        return cls(("record name", "description"))

    @staticmethod
    def allowed(molecule: Molecule) -> tuple[str, ...]:
        return PROTEIN_NAME_FIELDS if molecule is Molecule.PROTEIN else NUCLEOTIDE_NAME_FIELDS

    def resolve(self, values: dict[str, str], fallback: str) -> str:
        """Join the present, nonempty fields in order; ``fallback`` when none remains."""
        parts = [values[name] for name in self.fields if values.get(name)]
        return self.delimiter.join(parts) if parts else fallback

    def validate(self, molecule: Molecule) -> None:
        allowed = self.allowed(molecule)
        if (
            any(name not in allowed for name in self.fields)
            or len(set(self.fields)) != len(self.fields)
            or not is_single_line(self.delimiter)
        ):
            raise LocalError("Choose distinct supported naming fields and a single-line delimiter.")

    def to_json(self) -> dict[str, Any]:
        return {"fields": list(self.fields), "delimiter": self.delimiter}

    @classmethod
    def from_json(cls, data: object) -> NameTemplate:
        data = _object(data, "A name template", ("fields", "delimiter"))
        fields = data.get("fields")
        if not isinstance(fields, list) or not all(isinstance(name, str) for name in fields):
            raise LocalError("A name template needs a list of field names.")
        return cls(tuple(fields), _string(data.get("delimiter", DEFAULT_DELIMITER), "A delimiter"))


# ------------------------------------------------------------- provenance and records

_PROVENANCE_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class Provenance:
    """Where one sequence came from. Item format: camelCase keys, null fields omitted."""

    source: str
    record: str = ""
    original_header: str | None = None
    location: str | None = None
    qualifiers: dict[str, list[str]] = field(default_factory=dict)
    record_fields: dict[str, str] = field(default_factory=dict)
    supplied_translation: bool = False
    processing_notes: list[str] | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source,
            "record": self.record,
            "qualifiers": {key: list(values) for key, values in self.qualifiers.items()},
            "recordFields": dict(self.record_fields),
            "suppliedTranslation": self.supplied_translation,
        }
        if self.original_header is not None:
            data["originalHeader"] = self.original_header
        if self.location is not None:
            data["location"] = self.location
        if self.processing_notes is not None:
            data["processingNotes"] = list(self.processing_notes)
        return data

    def encode(self) -> str:
        """Compact, key-sorted text stored in the ``provenance`` column."""
        return _PROVENANCE_ENCODER.encode(self.to_json())

    @classmethod
    def from_json(cls, data: object) -> Provenance:
        try:
            if not isinstance(data, dict):
                raise TypeError("not an object")
            qualifiers = {
                str(key): [str(value) for value in values]
                for key, values in data.get("qualifiers", {}).items()
            }
            fields = {str(k): str(v) for k, v in data.get("recordFields", {}).items()}
            notes = data.get("processingNotes")
            header, location = data.get("originalHeader"), data.get("location")
            return cls(
                source=str(data["source"]),
                record=str(data.get("record", "")),
                original_header=None if header is None else str(header),
                location=None if location is None else str(location),
                qualifiers=qualifiers,
                record_fields=fields,
                supplied_translation=data.get("suppliedTranslation", False) is True,
                processing_notes=None if notes is None else [str(note) for note in notes],
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise LocalError("Sequence provenance is unreadable. Reimport this item.") from exc

    @classmethod
    def decode(cls, text: str) -> Provenance:
        try:
            return cls.from_json(json.loads(text))
        except ValueError as exc:
            raise LocalError("Sequence provenance is unreadable. Reimport this item.") from exc


@dataclass(frozen=True)
class SequenceInfo:
    """One row of a canonical index. ``length`` and ``offset`` are bytes in ``sequences.fa``;
    the residues start at ``offset`` and are ASCII except trusted translations."""

    id: str
    ordinal: int
    name: str
    length: int
    offset: int
    provenance: Provenance | None = None

    def to_json(self) -> dict[str, Any]:
        """Wire row. ``provenance`` (item format) is present only when it was loaded."""
        data: dict[str, Any] = {
            "id": self.id, "ordinal": self.ordinal, "name": self.name, "length": self.length,
        }
        if self.provenance is not None:
            data["provenance"] = self.provenance.to_json()
        return data


@dataclass(frozen=True)
class Manifest:
    """``manifest.json`` of a saved item or of a staged import (schema 1)."""

    id: str
    name: str
    role: Role
    molecule: Molecule
    created: str
    sequence_count: int
    total_length: int
    sources: tuple[str, ...]
    template: NameTemplate
    database_version: str | None = None
    schema: int = MANIFEST_SCHEMA

    def to_json(self) -> dict[str, Any]:
        """Item format: the reference's keys, with ``created`` as ISO-8601 UTC text."""
        data: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "name": self.name,
            "role": self.role.value,
            "molecule": self.molecule.value,
            "created": self.created,
            "sequenceCount": self.sequence_count,
            "totalLength": self.total_length,
            "sources": list(self.sources),
            "template": self.template.to_json(),
        }
        if self.database_version is not None:
            data["databaseVersion"] = self.database_version
        return data

    @classmethod
    def from_json(cls, data: object) -> Manifest:
        try:
            if not isinstance(data, dict):
                raise TypeError("not an object")
            if data.get("schema") != MANIFEST_SCHEMA:
                raise ValueError(f"unsupported schema {data.get('schema')!r}")
            created, version = data["created"], data.get("databaseVersion")
            moment = datetime.fromisoformat(created)
            if moment.utcoffset() is None or moment.utcoffset().total_seconds() != 0:
                raise ValueError("created is not a UTC time")
            counts = (data["sequenceCount"], data["totalLength"])
            sources = data["sources"]
            if (
                not is_uuid(data["id"])
                or not isinstance(data["name"], str)
                or any(type(n) is not int or n < 0 for n in counts)
                or not isinstance(sources, list)
                or not all(isinstance(s, str) for s in sources)
                or not (version is None or isinstance(version, str))
            ):
                raise ValueError("a field has the wrong type")
            return cls(
                id=data["id"],
                name=data["name"],
                role=Role(data["role"]),
                molecule=Molecule(data["molecule"]),
                created=created,
                sequence_count=counts[0],
                total_length=counts[1],
                sources=tuple(sources),
                template=NameTemplate.from_json(data["template"]),
                database_version=version,
            )
        except (KeyError, TypeError, ValueError, LocalError) as exc:
            raise LocalError("Saved item metadata is unreadable.", details=repr(exc)) from exc

    def encode(self) -> str:
        return json.dumps(self.to_json(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    @classmethod
    def decode(cls, text: str) -> Manifest:
        try:
            return cls.from_json(json.loads(text))
        except ValueError as exc:
            raise LocalError("Saved item metadata is unreadable.", details=repr(exc)) from exc

    def write(self, directory: Path) -> None:
        """Atomically replace ``directory/manifest.json``. Does not sync the directory."""
        _write_json(directory / MANIFEST_NAME, self.to_json())

    @classmethod
    def read(cls, directory: Path) -> Manifest:
        try:
            text = (directory / MANIFEST_NAME).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LocalError("Saved item metadata is unreadable.", details=repr(exc)) from exc
        return cls.decode(text)

    def summary(self) -> dict[str, Any]:
        """Wire form (snake_case) used for Library rows and run details."""
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role.value,
            "molecule": self.molecule.value,
            "created": self.created,
            "sequence_count": self.sequence_count,
            "total_length": self.total_length,
            "sources": list(self.sources),
            "template": self.template.to_json(),
            "database_version": self.database_version,
        }


@dataclass(frozen=True)
class Dataset:
    """A directory holding canonical sequences and their manifest: a saved item, a staged
    import or the unsaved input of the current job."""

    directory: Path
    manifest: Manifest

    @property
    def fasta(self) -> Path:
        return self.directory / FASTA_NAME

    @property
    def index(self) -> Path:
        return self.directory / INDEX_NAME

    @property
    def database(self) -> Path:
        """BLAST database path prefix (not a file)."""
        return self.directory / DATABASE_NAME

    @property
    def manifest_path(self) -> Path:
        return self.directory / MANIFEST_NAME

    @property
    def annotations(self) -> Path:
        return self.directory / ANNOTATIONS_NAME

    def with_manifest(self, manifest: Manifest) -> Dataset:
        return replace(self, manifest=manifest)


# ----------------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class FilesInput:
    """Whole FASTA/GenBank files, imported together as one collection, in order."""

    paths: tuple[Path, ...]


@dataclass(frozen=True)
class PasteInput:
    """Raw sequence or (multi-)FASTA text. Headerless text is one record named ``unnamed``."""

    text: str


@dataclass(frozen=True)
class SavedInput:
    """A saved Library item used in place, by identifier."""

    id: str


Input = FilesInput | PasteInput | SavedInput


def input_from_json(data: object) -> Input:
    """``{"kind": "files", "paths": [...]}``, ``{"kind": "paste", "text": ...}`` or
    ``{"kind": "saved", "id": ...}``."""
    if not isinstance(data, dict):
        raise LocalError("An input must be a JSON object.")
    kind = data.get("kind")
    if kind == "files":
        data = _object(data, "A file input", ("kind", "paths"))
        paths = data.get("paths")
        if not isinstance(paths, list) or not paths:
            raise LocalError("Choose at least one FASTA or GenBank file.")
        return FilesInput(tuple(absolute_path(path, "An input file") for path in paths))
    if kind == "paste":
        data = _object(data, "A pasted input", ("kind", "text"))
        return PasteInput(_string(data.get("text"), "Pasted input"))
    if kind == "saved":
        data = _object(data, "A saved input", ("kind", "id"))
        if not is_uuid(data.get("id")):
            raise LocalError("Choose a saved item.")
        return SavedInput(data["id"])
    raise LocalError("An input must be files, paste or saved.")


@dataclass(frozen=True)
class SaveRequest:
    """Save an import in the Library under ``name``; ``replacing`` names the item that an
    explicit Replace confirmation allows this save to replace."""

    name: str
    replacing: str | None = None

    @classmethod
    def from_json(cls, data: object) -> SaveRequest:
        data = _object(data, "A save request", ("name", "replacing"))
        replacing = data.get("replacing")
        if replacing is not None and not is_uuid(replacing):
            raise LocalError("The item to replace is not a saved item identifier.")
        return cls(_string(data.get("name"), "A Library name"), replacing)


@dataclass(frozen=True)
class InputRequest:
    """One side of a search, or the content of a new Library item."""

    input: Input
    save: SaveRequest | None = None
    template: NameTemplate = NameTemplate.default(Molecule.PROTEIN)

    @classmethod
    def from_json(cls, data: object, template: NameTemplate) -> InputRequest:
        """``{"input": {...}, "template": {...}?, "save": {...}|null?}``. A missing template
        takes ``template`` (the stored default for the side's molecule). ``save`` is ignored
        for a saved input, as in the reference (app target ``AppModel.swift:26-38``)."""
        data = _object(data, "An input request", ("input", "template", "save"))
        source = input_from_json(data.get("input"))
        chosen = NameTemplate.from_json(data["template"]) if "template" in data else template
        save = data.get("save")
        if save is None or isinstance(source, SavedInput):
            return cls(source, None, chosen)
        return cls(source, SaveRequest.from_json(save), chosen)


# --------------------------------------------------------------------------- settings

MATRICES = (
    "BLOSUM45", "BLOSUM50", "BLOSUM62", "BLOSUM80", "BLOSUM90", "PAM30", "PAM70", "PAM250",
)
FILTERING_CHOICES = ("default", "yes", "no")
SOFT_MASKING_CHOICES = ("default", "true", "false")
STRAND_CHOICES = ("both", "plus", "minus")
# Every BLAST+ flag a setting can add. The toolchain reports, per program, which of these
# its ``-help`` text documents (``reference ProcessRunner.swift:98-101``).
SETTING_FLAGS = (
    "num_threads", "word_size", "matrix", "reward", "penalty", "perc_identity", "gapopen",
    "gapextend", "dust", "seg", "soft_masking", "qcov_hsp_perc", "strand",
)


@dataclass(frozen=True)
class SettingRule:
    """Which flag one optional setting controls, for which programs. The page shows a control
    only when ``flag(program)`` is in the toolchain's supported set for that program."""

    name: str  # ``SearchSettings`` attribute and wire key
    kind: str  # count | number | percent | choice
    choices: tuple[str, ...] = ()

    def flag(self, program: Program) -> str | None:
        """BLAST+ flag (without the dash) for ``program``; ``None`` when it does not apply."""
        blastn = program is Program.BLASTN
        return {
            "threads": "num_threads",
            "word_size": "word_size",
            "matrix": None if blastn else "matrix",
            "reward": "reward" if blastn else None,
            "penalty": "penalty" if blastn else None,
            "identity": "perc_identity" if blastn else None,
            "gap_open": "gapopen" if program.has_gaps else None,
            "gap_extend": "gapextend" if program.has_gaps else None,
            "filtering": "dust" if blastn else "seg",
            "soft_masking": "soft_masking",
            "coverage": "qcov_hsp_perc",
            "strand": "strand" if program.has_strand else None,
        }[self.name]


# In argument order.
SETTING_RULES = (
    SettingRule("threads", "count"),
    SettingRule("word_size", "number"),
    SettingRule("matrix", "choice", ("", *MATRICES)),
    SettingRule("reward", "number"),
    SettingRule("penalty", "number"),
    SettingRule("identity", "percent"),
    SettingRule("gap_open", "number"),
    SettingRule("gap_extend", "number"),
    SettingRule("filtering", "choice", FILTERING_CHOICES),
    SettingRule("soft_masking", "choice", SOFT_MASKING_CHOICES),
    SettingRule("coverage", "percent"),
    SettingRule("strand", "choice", STRAND_CHOICES),
)
_TEXT_SETTINGS = (
    "evalue", "word_size", "matrix", "reward", "penalty", "gap_open", "gap_extend", "filtering",
    "soft_masking", "coverage", "identity", "strand",
)
_COUNT_SETTINGS = ("max_targets", "threads")


@dataclass(frozen=True)
class SearchSettings:
    """Engine settings. Text fields are passed to BLAST+ exactly as typed (never trimmed or
    reformatted); a blank field passes nothing and leaves the installed default in force."""

    evalue: str = "10"
    max_targets: int = 500
    threads: int = 1
    word_size: str = ""
    matrix: str = ""
    reward: str = ""
    penalty: str = ""
    gap_open: str = ""
    gap_extend: str = ""
    filtering: str = "default"
    soft_masking: str = "default"
    coverage: str = ""
    identity: str = ""
    strand: str = "both"

    def arguments(self, program: Program, supported: Collection[str]) -> list[str]:
        """BLAST+ arguments for these settings, in the reference's order.

        ``supported`` holds the flags (members of ``SETTING_FLAGS``, no dash) that the
        installed ``program`` documents in ``-help``. Rules, all from
        ``reference ProcessRunner.swift:182-241``:

        - ``-evalue`` and ``-max_target_seqs`` are always passed.
        - ``-num_threads N`` is passed whenever supported; without support any thread count
          other than 1 is an error.
        - A blank optional field passes nothing. A filled field whose flag is unsupported is
          an error naming the flag; it is never dropped silently.
        - Fields that do not apply to the program are ignored without error: matrix for
          blastn; reward, penalty and identity for every other program; gap costs for
          tblastx; strand for protein queries.
        - ``-strand`` is always passed for nucleotide queries, including the default ``both``.
        - Numeric fields must be finite numbers (``finite_number``); percentages 0 to 100.
        """
        evalue = finite_number(self.evalue)
        counts = (self.max_targets, self.threads)
        if evalue is None or evalue < 0 or any(type(n) is not int or n < 1 for n in counts):
            raise LocalError("Use a nonnegative finite E-value and positive target/thread counts.")
        args = ["-evalue", self.evalue, "-max_target_seqs", str(self.max_targets)]

        def add(flag: str, value: str, numeric: bool = True, percent: bool = False) -> None:
            if value == "":
                return
            if flag not in supported:
                raise LocalError(
                    f"The installed {program.value} does not support -{flag}. Reset this setting."
                )
            if numeric:
                number = finite_number(value)
                if number is None or (percent and not 0 <= number <= 100):
                    raise LocalError(f"Invalid value for {flag}.")
            args.extend(("-" + flag, value))

        if "num_threads" in supported:
            add("num_threads", str(self.threads))
        elif self.threads != 1:
            raise LocalError("This program has no thread-count option in the installed version.")
        add("word_size", self.word_size)
        if program is not Program.BLASTN:
            if self.matrix and self.matrix not in MATRICES:
                raise LocalError("Choose a supported protein matrix.")
            add("matrix", self.matrix, numeric=False)
        else:
            add("reward", self.reward)
            add("penalty", self.penalty)
            add("perc_identity", self.identity, percent=True)
        if program.has_gaps:
            add("gapopen", self.gap_open)
            add("gapextend", self.gap_extend)
        if self.filtering != "default":
            if self.filtering not in ("yes", "no"):
                raise LocalError("Invalid filtering choice.")
            add("dust" if program is Program.BLASTN else "seg", self.filtering, numeric=False)
        if self.soft_masking != "default":
            if self.soft_masking not in ("true", "false"):
                raise LocalError("Invalid masking choice.")
            add("soft_masking", self.soft_masking, numeric=False)
        add("qcov_hsp_perc", self.coverage, percent=True)
        if program.has_strand:
            if self.strand not in STRAND_CHOICES:
                raise LocalError("Invalid query strand.")
            add("strand", self.strand, numeric=False)
        return args

    def to_json(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_json(cls, data: object, defaults: SearchSettings | None = None) -> SearchSettings:
        """Wire settings over ``defaults``. Text settings must be JSON strings and the two
        counts JSON integers; unknown keys are refused. Values are checked by ``arguments``."""
        data = _object(data, "Search settings", cls.__dataclass_fields__)
        values: dict[str, Any] = {}
        for name, value in data.items():
            what = f"The search setting {name}"
            if name in _COUNT_SETTINGS:
                values[name] = _integer(value, what)
            else:
                values[name] = _string(value, what)
                if "\0" in value:
                    raise LocalError(f"{what} is not valid.")
        return replace(defaults or cls(), **values)


# ---------------------------------------------------------------------------- exports


class RowSemantics(StrEnum):
    HITS = "hits"
    HSPS = "hsps"

    @property
    def label(self) -> str:
        if self is RowSemantics.HITS:
            return "One row per subject hit"
        return "HSP detail · one row per alignment"


class ExportField(StrEnum):
    """Delimited export columns. The value is the column header; declaration order is the
    order offered to the user."""

    QUERY_NAME = "query_name"
    QUERY_ID = "query_id"
    QUERY_LENGTH = "query_length"
    SUBJECT_NAME = "subject_name"
    SUBJECT_ID = "subject_id"
    SUBJECT_LENGTH = "subject_length"
    MAX_BIT_SCORE = "max_hsp_bit_score"
    MIN_EVALUE = "min_hsp_evalue"
    COVERAGE = "reported_hsp_query_coverage_percent"
    TOTAL_BIT_SCORE = "total_hsp_bit_score"
    HSP_COUNT = "hsp_count"
    BEST_IDENTITY = "best_hsp_identity_percent"
    BEST_LENGTH = "best_hsp_alignment_length"
    BEST_GAPS = "best_hsp_gaps"
    BIT_SCORE = "hsp_bit_score"
    RAW_SCORE = "hsp_raw_score"
    EVALUE = "hsp_evalue"
    IDENTITY = "hsp_identity_percent"
    LENGTH = "hsp_alignment_length"
    GAPS = "hsp_gaps"
    QUERY_START = "hsp_query_start"
    QUERY_END = "hsp_query_end"
    SUBJECT_START = "hsp_subject_start"
    SUBJECT_END = "hsp_subject_end"
    QUERY_FRAME = "hsp_query_frame"
    SUBJECT_FRAME = "hsp_subject_frame"
    IDENTITIES = "hsp_identical_residues"
    POSITIVES = "hsp_positive_residues"
    QUERY_SEQUENCE = "hsp_aligned_query"
    SUBJECT_SEQUENCE = "hsp_aligned_subject"

    @property
    def semantics(self) -> RowSemantics | None:
        """Row level the field belongs to; ``None`` for the six fields valid at both."""
        return _FIELD_INFO[self][1]

    @property
    def level(self) -> str:
        """Wire name of ``semantics``: ``both``, ``hits`` or ``hsps``."""
        return self.semantics.value if self.semantics else "both"

    @property
    def label(self) -> str:
        return _FIELD_INFO[self][0]


_HITS, _HSPS = RowSemantics.HITS, RowSemantics.HSPS
_FIELD_INFO: dict[ExportField, tuple[str, RowSemantics | None]] = {
    ExportField.QUERY_NAME: ("Query name", None),
    ExportField.QUERY_ID: ("Query local ID", None),
    ExportField.QUERY_LENGTH: ("Query length", None),
    ExportField.SUBJECT_NAME: ("Subject name", None),
    ExportField.SUBJECT_ID: ("Subject local ID", None),
    ExportField.SUBJECT_LENGTH: ("Subject length", None),
    ExportField.MAX_BIT_SCORE: ("Max HSP bit score", _HITS),
    ExportField.MIN_EVALUE: ("Min HSP E-value", _HITS),
    ExportField.COVERAGE: ("Query coverage % (union of reported HSPs)", _HITS),
    ExportField.TOTAL_BIT_SCORE: ("Total HSP bit score", _HITS),
    ExportField.HSP_COUNT: ("HSP count", _HITS),
    ExportField.BEST_IDENTITY: ("Best-HSP identity %", _HITS),
    ExportField.BEST_LENGTH: ("Best-HSP alignment length", _HITS),
    ExportField.BEST_GAPS: ("Best-HSP gaps", _HITS),
    ExportField.BIT_SCORE: ("HSP bit score", _HSPS),
    ExportField.RAW_SCORE: ("HSP raw score", _HSPS),
    ExportField.EVALUE: ("HSP E-value", _HSPS),
    ExportField.IDENTITY: ("HSP identity %", _HSPS),
    ExportField.LENGTH: ("HSP alignment length", _HSPS),
    ExportField.GAPS: ("HSP gaps", _HSPS),
    ExportField.QUERY_START: ("HSP query start", _HSPS),
    ExportField.QUERY_END: ("HSP query end", _HSPS),
    ExportField.SUBJECT_START: ("HSP subject start", _HSPS),
    ExportField.SUBJECT_END: ("HSP subject end", _HSPS),
    ExportField.QUERY_FRAME: ("HSP query frame", _HSPS),
    ExportField.SUBJECT_FRAME: ("HSP subject frame", _HSPS),
    ExportField.IDENTITIES: ("HSP identical residues", _HSPS),
    ExportField.POSITIVES: ("HSP positive residues", _HSPS),
    ExportField.QUERY_SEQUENCE: ("HSP aligned query", _HSPS),
    ExportField.SUBJECT_SEQUENCE: ("HSP aligned subject", _HSPS),
}
_DEFAULT_FIELDS = {
    RowSemantics.HITS: (
        ExportField.QUERY_NAME, ExportField.QUERY_ID, ExportField.SUBJECT_NAME,
        ExportField.SUBJECT_ID, ExportField.MAX_BIT_SCORE,
        ExportField.MIN_EVALUE, ExportField.COVERAGE, ExportField.BEST_IDENTITY,
        ExportField.BEST_LENGTH, ExportField.BEST_GAPS, ExportField.HSP_COUNT,
    ),
    RowSemantics.HSPS: (
        ExportField.QUERY_NAME, ExportField.QUERY_ID, ExportField.SUBJECT_NAME,
        ExportField.SUBJECT_ID, ExportField.BIT_SCORE,
        ExportField.EVALUE, ExportField.IDENTITY, ExportField.LENGTH, ExportField.GAPS,
        ExportField.QUERY_START, ExportField.QUERY_END, ExportField.SUBJECT_START,
        ExportField.SUBJECT_END, ExportField.QUERY_FRAME, ExportField.SUBJECT_FRAME,
    ),
}
DELIMITERS = (",", "\t")


@dataclass(frozen=True)
class DelimitedOptions:
    """Row level, ordered columns and delimiter of a CSV/TSV export."""

    semantics: RowSemantics = RowSemantics.HITS
    fields: tuple[ExportField, ...] | None = None
    delimiter: str = ","

    def __post_init__(self) -> None:
        if self.fields is None:
            object.__setattr__(self, "fields", self.defaults(self.semantics))
        else:
            object.__setattr__(self, "fields", tuple(self.fields))

    @staticmethod
    def defaults(semantics: RowSemantics) -> tuple[ExportField, ...]:
        return _DEFAULT_FIELDS[semantics]

    @staticmethod
    def available(semantics: RowSemantics) -> tuple[ExportField, ...]:
        """Fields selectable at a row level, in offer order."""
        return tuple(f for f in ExportField if f.semantics in (None, semantics))

    @property
    def needs_sequences(self) -> bool:
        return (
            ExportField.QUERY_SEQUENCE in self.fields
            or ExportField.SUBJECT_SEQUENCE in self.fields
        )

    def validate(self) -> None:
        if (
            not self.fields
            or len(set(self.fields)) != len(self.fields)
            or self.delimiter not in DELIMITERS
            or any(f.semantics not in (None, self.semantics) for f in self.fields)
        ):
            raise LocalError("Choose distinct export fields appropriate for the row semantics.")

    def row(self, values: Iterable[str]) -> str:
        """One CRLF-terminated record. A value is quoted (inner quotes doubled) when it
        holds the delimiter, a double quote, LF or CR.

        The reference tests these per grapheme cluster, so it leaves a CR LF pair, or a
        quote or delimiter followed by a combining mark, unquoted
        (``reference Exports.swift:117-123``). This port tests per code point: the
        output is identical for every value without those sequences and stays valid CSV for
        the rest.
        """
        special = (self.delimiter, '"', "\n", "\r")
        return (
            self.delimiter.join(
                '"' + value.replace('"', '""') + '"' if any(s in value for s in special) else value
                for value in values
            )
            + "\r\n"
        )

    @property
    def header(self) -> str:
        return self.row(field.value for field in self.fields)

    def with_delimiter(self, delimiter: str) -> DelimitedOptions:
        return replace(self, delimiter=delimiter)

    def to_json(self) -> dict[str, Any]:
        return {"semantics": self.semantics.value, "fields": [f.value for f in self.fields]}

    @classmethod
    def from_json(cls, data: object, delimiter: str = ",") -> DelimitedOptions:
        """``{"semantics": "hits"|"hsps", "fields": [...]?}``; missing fields take the
        defaults of the row level. The delimiter comes from the export format, never from
        the wire. The result is validated."""
        data = _object(data, "Export options", ("semantics", "fields"))
        semantics = _choice(RowSemantics, data.get("semantics", "hits"), "Row semantics")
        names = data.get("fields")
        if names is None:
            fields = None
        elif isinstance(names, list) and all(_member(ExportField, n) for n in names):
            fields = tuple(ExportField(name) for name in names)
        else:
            raise LocalError("Choose distinct export fields appropriate for the row semantics.")
        options = cls(semantics, fields, delimiter)
        options.validate()
        return options


class ExportFormat(StrEnum):
    CSV = "csv"
    TSV = "tsv"
    HTML = "html"
    XML = "xml"
    TEXT = "text"
    FASTA = "fasta"
    SVG = "svg"

    @property
    def extension(self) -> str:
        return {ExportFormat.TEXT: "txt", ExportFormat.FASTA: "fa"}.get(self, self.value)

    @property
    def label(self) -> str:
        return {
            ExportFormat.CSV: "CSV",
            ExportFormat.TSV: "TSV",
            ExportFormat.HTML: "Offline HTML report",
            ExportFormat.XML: "Standard BLAST XML · all queries",
            ExportFormat.TEXT: "Raw BLAST pairwise text · all queries",
            ExportFormat.FASTA: "Full-length subject FASTA",
            ExportFormat.SVG: "Graphical overview SVG",
        }[self]

    @property
    def whole_run(self) -> bool:
        """BLAST+ writes the complete recorded report; no query, filter or selection scope."""
        return self in (ExportFormat.XML, ExportFormat.TEXT)

    @property
    def delimited(self) -> bool:
        return self in (ExportFormat.CSV, ExportFormat.TSV)

    @property
    def delimiter(self) -> str | None:
        return {ExportFormat.CSV: ",", ExportFormat.TSV: "\t"}.get(self)

    def suggested_name(self, program: Program, day: str) -> str:
        """Default file name offered by the save panel; ``day`` is the local ``YYYY-MM-DD``."""
        return f"Kblast-local-{program.value}-{day}.{self.extension}"


# -------------------------------------------------------------- result scope and sort


class HitSort(StrEnum):
    """Hit-table orders. Each has one fixed direction; ties always break by hit id."""

    SCORE = "score"
    EVALUE = "evalue"
    IDENTITY = "identity"
    COVERAGE = "coverage"
    NAME = "name"

    @property
    def order_by(self) -> str:
        """SQL ordering term over ``hit h``, best ``hsp b`` and ``subjects.seq s``."""
        return {
            HitSort.SCORE: "h.bits DESC",
            HitSort.EVALUE: "h.evalue ASC",
            HitSort.IDENTITY: "b.identity DESC",
            HitSort.COVERAGE: "h.coverage DESC",
            HitSort.NAME: "s.name COLLATE NOCASE ASC",
        }[self]

    @property
    def descending(self) -> bool:
        return self in (HitSort.SCORE, HitSort.IDENTITY, HitSort.COVERAGE)

    @property
    def label(self) -> str:
        return {
            HitSort.SCORE: "Max bits",
            HitSort.EVALUE: "Min E-value",
            HitSort.IDENTITY: "Best-HSP identity %",
            HitSort.COVERAGE: "Query coverage %",
            HitSort.NAME: "Subject name",
        }[self]


@dataclass(frozen=True)
class ResultScope:
    """Which hits a page, count or export covers.

    ``query_id`` ``None`` means all queries. ``filter`` is a case-insensitive substring of
    the subject name followed by a space and the subject id; empty matches everything.
    ``selected`` ``None`` means no selection restriction; an empty set matches nothing.
    """

    query_id: str | None = None
    filter: str = ""
    selected: frozenset[int] | None = None

    @property
    def restricted(self) -> bool:
        return self.query_id is not None or self.filter != "" or self.selected is not None

    def for_query(self, query_id: str) -> ResultScope:
        return replace(self, query_id=query_id)

    @classmethod
    def from_json(cls, data: object) -> ResultScope:
        """``{"query_id": "kb3"|null, "filter": "", "selected": [12, 40]|null}``; every key
        optional. Selected hit ids must be positive JSON integers."""
        data = _object(data, "An export scope", ("query_id", "filter", "selected"))
        query_id, selected = data.get("query_id"), data.get("selected")
        if query_id is not None and not is_sequence_id(query_id):
            raise LocalError("The export scope names an unknown query.")
        if selected is not None:
            if not isinstance(selected, list) or any(
                type(i) is not int or i < 1 for i in selected
            ):
                raise LocalError("Selected hits must be a list of hit identifiers.")
            selected = frozenset(selected)
        return cls(query_id, _string(data.get("filter", ""), "A filter"), selected)


_SEQUENCE_ID = re.compile(rf"{SEQUENCE_ID_PREFIX}[1-9][0-9]*")


def is_sequence_id(text: object) -> bool:
    return isinstance(text, str) and _SEQUENCE_ID.fullmatch(text) is not None


# --------------------------------------------------------------------- search request


@dataclass(frozen=True)
class SearchRequest:
    program: Program
    query: InputRequest
    subject: InputRequest
    settings: SearchSettings = SearchSettings()
    mode: OutputMode = DEFAULT_MODE
    csv: DelimitedOptions | None = None
    csv_destination: Path | None = None

    def validate(self) -> None:
        """Checks that need no toolchain (``reference Engine.swift:190-195``)."""
        if self.mode is OutputMode.CSV:
            if self.csv_destination is None or self.csv is None:
                raise LocalError("Choose a CSV destination and fields before running.")
            self.csv.validate()

    @classmethod
    def from_json(cls, data: object, preferences: Preferences | None = None) -> SearchRequest:
        """Wire search body (see ``kblast.local.routes``). Missing templates and a missing
        ``threads`` setting take the stored preferences. ``discard_current`` and
        ``expected_result`` belong to the session. Other unknown keys are refused.
        ``csv`` and ``csv_destination`` are read only in CSV-only mode."""
        keys = (
            "program", "query", "subject", "settings", "mode", "csv", "csv_destination",
            "discard_current", "expected_result",
        )
        data = _object(data, "A search request", keys)
        preferences = preferences or Preferences()
        program = _choice(Program, data.get("program"), "The program")
        mode = _choice(OutputMode, data.get("mode", DEFAULT_MODE.value), "The output mode")
        defaults = SearchSettings(threads=preferences.threads)
        settings = SearchSettings.from_json(data.get("settings", {}), defaults)
        csv, destination = None, None
        if mode is OutputMode.CSV:
            if data.get("csv") is None or data.get("csv_destination") is None:
                raise LocalError("Choose a CSV destination and fields before running.")
            csv = DelimitedOptions.from_json(data["csv"])
            destination = absolute_path(data["csv_destination"], "The CSV destination")
        return cls(
            program,
            InputRequest.from_json(data.get("query"), preferences.template(program.query)),
            InputRequest.from_json(data.get("subject"), preferences.template(program.subject)),
            settings,
            mode,
            csv,
            destination,
        )


# ------------------------------------------------------------------------ preferences


@dataclass(frozen=True)
class Preferences:
    """``preferences.json`` in the Local root (snake_case, schema 1).

    BLAST+ source precedence: ``blast_folder`` when set (no fallback when it fails); else the
    registered ``kblast`` shared-Resources record when ``use_shared_resources`` is true and
    the record exists (an unresolvable record is an error, not a fallback); else discovery.
    """

    blast_folder: str | None = None
    use_shared_resources: bool = True
    protein_template: NameTemplate = NameTemplate.default(Molecule.PROTEIN)
    nucleotide_template: NameTemplate = NameTemplate.default(Molecule.NUCLEOTIDE)
    threads: int = 1

    def template(self, molecule: Molecule) -> NameTemplate:
        protein = molecule is Molecule.PROTEIN
        return self.protein_template if protein else self.nucleotide_template

    def validate(self) -> None:
        self.protein_template.validate(Molecule.PROTEIN)
        self.nucleotide_template.validate(Molecule.NUCLEOTIDE)
        if type(self.threads) is not int or self.threads < 1:
            raise LocalError("Thread count must be positive.")

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": PREFERENCES_SCHEMA,
            "blast_folder": self.blast_folder,
            "use_shared_resources": self.use_shared_resources,
            "protein_template": self.protein_template.to_json(),
            "nucleotide_template": self.nucleotide_template.to_json(),
            "threads": self.threads,
        }

    @classmethod
    def from_json(cls, data: object) -> Preferences:
        if not isinstance(data, dict) or data.get("schema") != PREFERENCES_SCHEMA:
            raise LocalError("Local BLAST preferences are unreadable.")
        folder = data.get("blast_folder")
        if folder is not None:
            folder = str(absolute_path(folder, "The BLAST+ folder"))
        shared = data.get("use_shared_resources", True)
        if not isinstance(shared, bool):
            raise LocalError("Local BLAST preferences are unreadable.")
        templates = [
            NameTemplate.from_json(data[key]) if key in data else NameTemplate.default(molecule)
            for key, molecule in (
                ("protein_template", Molecule.PROTEIN),
                ("nucleotide_template", Molecule.NUCLEOTIDE),
            )
        ]
        preferences = cls(folder, shared, templates[0], templates[1], data.get("threads", 1))
        preferences.validate()
        return preferences

    @classmethod
    def load(cls, root: Path) -> Preferences:
        """Stored preferences; defaults when the file is missing or unreadable, as in the
        reference (app target ``AppModel.swift:84-86``)."""
        try:
            return cls.from_json(json.loads((root / PREFERENCES_NAME).read_text(encoding="utf-8")))
        except (OSError, ValueError, LocalError):
            return cls()

    def save(self, root: Path) -> None:
        self.validate()
        _write_json(root / PREFERENCES_NAME, self.to_json())

    def wire(self) -> dict[str, Any]:
        """The user-editable part exposed by ``GET /api/local/preferences``."""
        return {
            "threads": self.threads,
            "protein_template": self.protein_template.to_json(),
            "nucleotide_template": self.nucleotide_template.to_json(),
        }

    def updated(self, data: object) -> Preferences:
        """A validated copy with the wire keys present in ``data`` replaced. The BLAST+
        source keys change only through the toolchain routes."""
        data = _object(
            data, "Preferences", ("threads", "protein_template", "nucleotide_template")
        )
        changes: dict[str, Any] = {}
        if "threads" in data:
            changes["threads"] = _integer(data["threads"], "Thread count")
        for key in ("protein_template", "nucleotide_template"):
            if key in data:
                changes[key] = NameTemplate.from_json(data[key])
        preferences = replace(self, **changes)
        preferences.validate()
        return preferences


# --------------------------------------------------------------- operations and stages


class OperationKind(StrEnum):
    """The Local operations; at most one runs at a time."""

    SEARCH = "search"
    CREATE = "create"
    REBUILD = "rebuild"
    DELETE = "delete"
    RENAME = "rename"
    EXPORT = "export"
    PREVIEW = "preview"
    TOOLCHAIN = "toolchain"
    DISMISS = "dismiss"
    REFRESH = "refresh"


class OutcomeStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ToolchainState(StrEnum):
    UNCHECKED = "unchecked"  # no probe has run in this session
    CHECKING = "checking"  # the probe operation is running
    READY = "ready"  # eight tools, one version at or above the floor
    PROBLEM = "problem"  # a source was found but a tool is missing, mixed or too old
    MISSING = "missing"  # no BLAST+ folder was found


class ToolchainSourceKind(StrEnum):
    CONFIGURED = "configured"  # the folder chosen in Settings
    SHARED = "shared"  # the registered ``kblast`` shared-Resources record
    DISCOVERED = "discovered"  # PATH or a conventional install folder
    NONE = "none"


# Exact stage strings shown in the status bar and asserted by tests
# (``reference Engine.swift:139-259``; app target ``AppModel.swift:79-389``).
STAGE_PREPARING_SEARCH = "Preparing search"
STAGE_IMPORTING_QUERIES = "Importing queries"
STAGE_IMPORTING_SUBJECTS = "Importing subjects"
STAGE_BUILDING_DATABASE = "Building subject database"
STAGE_SAVING_QUERIES = "Saving queries"
STAGE_SAVING_DATABASE = "Saving database"
STAGE_REBUILDING_DATABASE = "Rebuilding database"
STAGE_WRITING_CSV = "Writing CSV"
STAGE_FORMATTING_INDEX = "Formatting result index"
STAGE_INDEXING_HITS = "Indexing hits"
STAGE_DISMISSING_RESULT = "Dismissing result"
STAGE_CHECKING_TOOLS = "Checking BLAST+ executables"
STAGE_READING_PREVIEW = "Reading name preview"
STAGE_CREATING_ITEM = "Creating Library item"
STAGE_DELETING_ITEM = "Deleting saved item"
STAGE_RENAMING_ITEM = "Renaming saved item"
STAGE_REFRESHING_LIBRARY = "Refreshing Library"
STAGE_CANCELLING = "Cancelling · waiting for owned processes to stop"
# Stage an operation shows from the moment it starts until its first reported stage. An
# export starts at ``stage_exporting(format)``.
INITIAL_STAGES = {
    OperationKind.SEARCH: STAGE_PREPARING_SEARCH,
    OperationKind.CREATE: STAGE_CREATING_ITEM,
    OperationKind.REBUILD: STAGE_REBUILDING_DATABASE,
    OperationKind.DELETE: STAGE_DELETING_ITEM,
    OperationKind.RENAME: STAGE_RENAMING_ITEM,
    OperationKind.PREVIEW: STAGE_READING_PREVIEW,
    OperationKind.TOOLCHAIN: STAGE_CHECKING_TOOLS,
    OperationKind.DISMISS: STAGE_DISMISSING_RESULT,
    OperationKind.REFRESH: STAGE_REFRESHING_LIBRARY,
}
CANCELLED_MESSAGE = "Operation cancelled."
SEARCH_CANCELLED_MESSAGE = "Search cancelled. Items already saved stay in the Library."


def stage_importing(role: Role) -> str:
    return STAGE_IMPORTING_QUERIES if role is Role.QUERY else STAGE_IMPORTING_SUBJECTS


def stage_saving(role: Role) -> str:
    return STAGE_SAVING_QUERIES if role is Role.QUERY else STAGE_SAVING_DATABASE


def stage_running(program: Program) -> str:
    return f"Running {program.value}"


def stage_exporting(format: ExportFormat) -> str:
    """``Exporting CSV``, ``TSV``, ``HTML``, ``XML``, ``TEXT``, ``FASTA`` or ``SVG``."""
    return f"Exporting {format.value.upper()}"


def saved_notice(manifest: Manifest) -> str:
    return f"Saved {manifest.name}"


# ------------------------------------------------------------------------ definitions

METRIC_NOTE = (
    "Subject metrics: maximum HSP bit score, minimum HSP E-value, union coverage of reported "
    "HSPs. Identity, length and gaps describe one best HSP (highest bit score, then lowest "
    "E-value, then engine order). Coordinates are 1-based inclusive in each underlying "
    "molecule."
)

ORIENTATION_NOTES = {
    Program.BLASTP: "Both spans use amino acid positions.",
    Program.BLASTN: "Both nucleotide spans show the aligned strand.",
    Program.BLASTX: "The signed query frame identifies the strand and reading frame.",
    Program.TBLASTN: "The signed subject frame identifies the strand and reading frame.",
    Program.TBLASTX: "Signed frames identify the strand and reading frame on both sides.",
}


def definitions() -> dict[str, Any]:
    """Static tables served by ``GET /api/local/definitions`` so the page never restates
    them. Everything here derives from this module."""
    return {
        "sequence_id_prefix": SEQUENCE_ID_PREFIX,
        "programs": [
            {
                "id": p.value,
                "query": p.query.value,
                "subject": p.subject.value,
                "default_task": p.default_task,
                "has_gaps": p.has_gaps,
                "has_strand": p.has_strand,
                "query_step": p.query_step,
                "subject_step": p.subject_step,
                "orientation_note": ORIENTATION_NOTES[p],
            }
            for p in Program
        ],
        "molecules": [{"id": m.value, "label": m.label, "unit": m.unit} for m in Molecule],
        "roles": [{"id": r.value, "folder": r.folder} for r in Role],
        "modes": [
            {
                "id": m.value,
                "label": m.label,
                "has_alignments": m.has_alignments,
                "default": m is DEFAULT_MODE,
            }
            for m in OutputMode
        ],
        "name_fields": {m.value: list(NameTemplate.allowed(m)) for m in Molecule},
        "name_templates": {m.value: NameTemplate.default(m).to_json() for m in Molecule},
        "settings": {
            "defaults": SearchSettings().to_json(),
            "matrices": list(MATRICES),
            "rules": [
                {
                    "name": rule.name,
                    "kind": rule.kind,
                    "choices": list(rule.choices),
                    "flags": {p.value: rule.flag(p) for p in Program},
                }
                for rule in SETTING_RULES
            ],
        },
        "row_semantics": [{"id": s.value, "label": s.label} for s in RowSemantics],
        "export_fields": [
            {"id": f.value, "label": f.label, "level": f.level} for f in ExportField
        ],
        "export_defaults": {
            s.value: [f.value for f in DelimitedOptions.defaults(s)] for s in RowSemantics
        },
        "export_formats": [
            {
                "id": f.value,
                "label": f.label,
                "extension": f.extension,
                "whole_run": f.whole_run,
                "delimited": f.delimited,
                "requires_overview": f is ExportFormat.SVG,
            }
            for f in ExportFormat
        ],
        "sorts": [
            {"id": s.value, "label": s.label, "descending": s.descending} for s in HitSort
        ],
        "limits": {
            "hits": HIT_PAGE_SIZE,
            "queries": QUERY_PAGE_SIZE,
            "alignment_columns": ALIGNMENT_COLUMNS,
            "sequences": SEQUENCE_PAGE_SIZE,
            "preview_residues": PREVIEW_RESIDUES,
            "preview_names": PREVIEW_NAMES,
            "paste_request_bytes": PASTE_REQUEST_BYTES,
        },
        "score_band_bits": list(SCORE_BAND_BITS),
        "metric_note": METRIC_NOTE,
        "stages": {
            "cancelling": STAGE_CANCELLING,
            "initial": {kind.value: stage for kind, stage in INITIAL_STAGES.items()},
        },
    }
