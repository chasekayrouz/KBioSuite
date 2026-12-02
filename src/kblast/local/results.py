"""The per-job result index: HSP rows from BLAST+ tabular output and grouped subject hits.

Ports ``reference Results.swift:3-238`` and the tabular row parser of
``reference Exports.swift:127-145``. The index is ``results.sqlite`` in the job
workspace; the page never receives a whole result and the server never holds one in memory.

Metric convention (Local only; the NCBI workspace has its own and they are never merged): a
hit is one query-subject pair. Its bit score is the maximum over its HSPs, its E-value the
minimum, its coverage the union of reported HSP query spans over the query length (capped
at 100), its total the sum of HSP bit scores. Identity, alignment length and gaps shown for
a hit are those of its best HSP: highest bit score, then lowest E-value, then engine row
order.

Tabular input: ``tabular_format`` columns, tab separated, one HSP per line, in engine
order. Empty lines and lines starting with ``#`` are skipped. Identifiers lose one leading
``lcl|``. Columns 3 to 18 must be finite numbers (``models.finite_number``).
"""

import json
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import (
    ALIGNMENT_COLUMNS,
    HIT_PAGE_SIZE,
    QUERY_PAGE_SIZE,
    Cancellation,
    Dataset,
    HitSort,
    LocalError,
    NotFound,
    Program,
    ResultScope,
    finite_number,
    strip_local_prefix,
)
from .sequences import Lines, SequenceReader, cancellable, connect
from .textrules import parse_int

# BLAST+ ``-outfmt 6`` columns, in order. ``qseq``/``sseq`` follow only when alignments are
# stored.
TABULAR_FIELDS = (
    "qseqid", "sseqid", "qlen", "slen", "bitscore", "score", "evalue", "pident", "length",
    "gaps", "qstart", "qend", "sstart", "send", "qframe", "sframe", "nident", "positive",
)
ALIGNMENT_FIELDS = ("qseq", "sseq")
# ``hsp.id`` is the 1-based engine row order. ``hit.best`` references ``hsp.id``. ``hit.id``
# values are assigned in ``qid, sid`` text order, so two ingests of the same archive give the
# same hit ids (table-only exports with sequence fields depend on it).
SCHEMA = """
CREATE TABLE hsp (id INTEGER PRIMARY KEY, qid TEXT, sid TEXT, qlen INTEGER, slen INTEGER,
  bits REAL, score REAL, evalue REAL, identity REAL, length INTEGER, gaps INTEGER,
  qs INTEGER, qe INTEGER, ss INTEGER, se INTEGER, qframe INTEGER, sframe INTEGER,
  nident INTEGER, positive INTEGER, qseq TEXT, sseq TEXT);
CREATE TABLE hit (id INTEGER PRIMARY KEY, qid TEXT, sid TEXT, bits REAL, evalue REAL,
  coverage REAL, total REAL, count INTEGER, best INTEGER);
"""
INSERT_HSP = "INSERT INTO hsp VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
# Run after all rows are inserted, inside the transaction opened with ``BEGIN IMMEDIATE``,
# under ``sequences.cancellable``.
AGGREGATE = """
INSERT INTO hit(qid,sid,bits,evalue,coverage,total,count,best)
WITH spans AS (
  SELECT id,qid,sid,qlen,bits,evalue, min(qs,qe) AS lo, max(qs,qe) AS hi FROM hsp
), ordered AS (
  SELECT *, max(hi) OVER(PARTITION BY qid,sid ORDER BY lo,hi,id
      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev,
    row_number() OVER(PARTITION BY qid,sid ORDER BY bits DESC,evalue ASC,id ASC) AS rank
  FROM spans
) SELECT qid,sid,max(bits),min(evalue),
    min(100.0,100.0*sum(max(0,hi-max(lo-1,coalesce(prev,0))))/max(qlen)),
    bit_score_sum(CAST(bits AS REAL)),count(*),max(CASE WHEN rank=1 THEN id END)
  FROM ordered GROUP BY qid,sid ORDER BY qid,sid;
"""
ID_MISMATCH = "BLAST result IDs did not round-trip to the imported sequences."
UNMATCHED_IDS = (
    "SELECT count(*) FROM hsp h LEFT JOIN queries.seq q ON h.qid=q.id "
    "LEFT JOIN subjects.seq s ON h.sid=s.id WHERE q.id IS NULL OR s.id IS NULL"
)
# Hit queries join the best HSP and both attached sequence indices.
HIT_JOINS = (
    " FROM hit h JOIN hsp b ON b.id=h.best JOIN queries.seq q ON q.id=h.qid "
    "JOIN subjects.seq s ON s.id=h.sid"
)
# Scope predicate; a query id adds `` AND h.qid=?`` and a selection adds
# `` AND h.id IN (SELECT value FROM json_each(?))`` bound to a JSON array of integers.
FILTER_CLAUSE = " WHERE instr(lower(s.name || ' ' || s.id),lower(?))>0"
HSP_ORDER = " ORDER BY bits DESC,evalue ASC,id ASC"
# Read numeric columns through SQLite's typed conversions, matching sqlite3_column_int64
# and sqlite3_column_double even for finite input text outside the column's usual type.
HSP_NUMBERS = ",".join(
    f"CAST(b.{column} AS {kind})"
    for kind, columns in (
        ("INTEGER", "qlen slen"), ("REAL", "bits score evalue identity"),
        ("INTEGER", "length gaps qs qe ss se qframe sframe nident positive"),
    )
    for column in columns.split()
)
HSP_SUMMARY = "b.id,b.qid,b.sid," + HSP_NUMBERS
HSP_QUERY = ("SELECT " + HSP_SUMMARY + ",b.qseq,b.sseq FROM hsp b WHERE qid=? AND sid=?"
             + HSP_ORDER)


class BitScoreSum:
    """Sum the decimal scores printed by BLAST before converting the total for storage."""

    def __init__(self):
        self.total = Decimal(0)

    def step(self, score: float) -> None:
        self.total += Decimal(str(score))

    def finalize(self) -> float:
        return float(self.total)


def tabular_format(alignments: bool) -> str:
    """The ``-outfmt`` value for BLAST+ and ``blast_formatter``
    (``reference Results.swift:64-68``)."""
    fields = TABULAR_FIELDS + (ALIGNMENT_FIELDS if alignments else ())
    return "6 " + " ".join(fields)


@dataclass
class Hsp:
    """One alignment. Coordinates are 1-based inclusive in each underlying molecule; a
    reversed strand has start greater than end; frames are 0 or signed 1 to 3."""

    id: int
    query_id: str
    subject_id: str
    query_length: int
    subject_length: int
    bit_score: float
    raw_score: float
    evalue: float
    identity: float
    length: int
    gaps: int
    query_start: int
    query_end: int
    subject_start: int
    subject_end: int
    query_frame: int
    subject_frame: int
    identities: int
    positives: int
    query_sequence: str | None = None
    subject_sequence: str | None = None

    def to_json(self) -> dict[str, Any]:
        """Wire form: every field by its attribute name; the two aligned strings only when
        loaded."""
        data = dict(self.__dict__)
        for name in ("query_sequence", "subject_sequence"):
            if data[name] is None:
                del data[name]
        return data


@dataclass
class Hit:
    """One query-subject pair with its aggregates and best HSP (without aligned strings)."""

    id: int
    query_id: str
    subject_id: str
    query_name: str
    subject_name: str
    max_bit_score: float
    min_evalue: float
    coverage: float
    total_bit_score: float
    hsp_count: int
    best: Hsp

    def to_json(self) -> dict[str, Any]:
        """Wire row of a hit page. The query name is in the page envelope, not repeated."""
        return {
            "id": self.id,
            "query_id": self.query_id,
            "subject_id": self.subject_id,
            "subject_name": self.subject_name,
            "max_bit_score": self.max_bit_score,
            "min_evalue": self.min_evalue,
            "coverage": self.coverage,
            "total_bit_score": self.total_bit_score,
            "hsp_count": self.hsp_count,
            "best": self.best.to_json(),
        }


def parse_hsp(line: str, ordinal: int) -> Hsp:
    """Parse one tabular line for the CSV-only stream
    (``reference Exports.swift:127-145``): 18 or 20 tab-separated fields (empty
    fields kept), fields 3 to 18 finite, the integer columns valid ``textrules.parse_int``
    text; ``id`` is ``ordinal``. Errors: "Unexpected BLAST tabular output." and "Expected
    integer BLAST field."."""
    fields = line.split("\t")
    if len(fields) not in (18, 20):
        raise LocalError("Unexpected BLAST tabular output.")
    numbers = [
        *map(parse_int, fields[2:4]),
        *map(finite_number, fields[4:8]),
        *map(parse_int, fields[8:18]),
    ]
    if None in numbers:
        # Validate the full row before reporting a field that is finite but not an integer.
        if any(finite_number(value) is None for value in fields[2:18]):
            raise LocalError("Unexpected BLAST tabular output.")
        raise LocalError("Expected integer BLAST field.")
    return Hsp(
        ordinal,
        strip_local_prefix(fields[0]),
        strip_local_prefix(fields[1]),
        *numbers,
        *fields[18:],
    )


def _scope(scope: ResultScope) -> tuple[str, list[str]]:
    where = FILTER_CLAUSE
    binds = [scope.filter]
    if scope.query_id is not None:
        where += " AND h.qid=?"
        binds.append(scope.query_id)
    if scope.selected is not None:
        where += " AND h.id IN (SELECT value FROM json_each(?))"
        binds.append(json.dumps(list(scope.selected)))
    return where, binds


def _check_page(offset: int, limit: int, maximum: int) -> None:
    if offset < 0 or not 1 <= limit <= maximum:
        raise LocalError(f"Choose a nonnegative offset and a page size from 1 to {maximum}.")


class ResultIndex:
    """One job's HSPs, hits and two attached read-only sequence catalogs.

    Create and ingest on the worker. Open a separate read-only instance per reader.
    """

    def __init__(self, path: Path, query: Dataset, subject: Dataset, create: bool = False):
        self.path = path
        self.query = query
        self.subject = subject
        self._sql = connect(path, read_only=not create)
        try:
            for alias, dataset in (("queries", query), ("subjects", subject)):
                uri = dataset.index.resolve().as_uri() + "?mode=ro"
                self._sql.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
            if create:
                self._sql.create_aggregate("bit_score_sum", 1, BitScoreSum)
                self._sql.executescript("BEGIN;" + SCHEMA + "COMMIT;")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._sql.close()

    def __enter__(self) -> ResultIndex:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def cancellable(self, cancel: Cancellation) -> AbstractContextManager:
        return cancellable(self._sql, cancel)

    def ingest(self, tabular: Path, alignments: bool, cancel: Cancellation) -> None:
        """Publish HSPs and their aggregates in one transaction after both IDs resolve."""
        cancel.check()
        try:
            self._sql.execute("BEGIN IMMEDIATE")
            with self.cancellable(cancel), closing(Lines(tabular, cancel)) as lines:
                for line in lines:
                    if not line or line.startswith("#"):
                        continue
                    fields = line.split("\t")
                    if len(fields) != (20 if alignments else 18):
                        raise LocalError("BLAST returned an unexpected tabular column count.")
                    if any(finite_number(value) is None for value in fields[2:18]):
                        raise LocalError("BLAST returned an invalid numeric result.")
                    fields[:2] = map(strip_local_prefix, fields[:2])
                    if not alignments:
                        fields.extend((None, None))
                    self._sql.execute(INSERT_HSP, fields)
                cancel.check()
                if self._sql.execute(UNMATCHED_IDS).fetchone()[0]:
                    raise LocalError(ID_MISMATCH)
                self._sql.execute("CREATE INDEX hsp_pair ON hsp(qid,sid)")
                self._sql.execute(AGGREGATE)
                self._sql.execute("CREATE INDEX hit_query ON hit(qid,bits DESC,id)")
                cancel.check()
                self._sql.execute("COMMIT")
        except BaseException:
            if self._sql.in_transaction:
                self._sql.execute("ROLLBACK")
            raise

    @property
    def hit_count(self) -> int:
        return self._sql.execute("SELECT count(*) FROM hit").fetchone()[0]

    @property
    def hsp_count(self) -> int:
        return self._sql.execute("SELECT count(*) FROM hsp").fetchone()[0]

    def count(self, scope: ResultScope) -> int:
        where, binds = _scope(scope)
        return self._sql.execute("SELECT count(*)" + HIT_JOINS + where, binds).fetchone()[0]

    def each_hit(
        self,
        scope: ResultScope,
        sort: HitSort = HitSort.SCORE,
        limit: int | None = None,
        offset: int = 0,
        *,
        group_queries: bool = False,
    ) -> Iterator[Hit]:
        """Stream scoped hits. Avoid reading aligned strings for the best-HSP summary."""
        where, binds = _scope(scope)
        query_order = "q.ordinal," if group_queries and scope.query_id is None else ""
        sql = (
            "SELECT h.id,h.qid,h.sid,q.name,s.name,CAST(h.bits AS REAL),CAST(h.evalue AS REAL),"
            "coalesce(h.coverage,0.0),h.total,h.count,"
            + HSP_SUMMARY
            + HIT_JOINS
            + where
            + f" ORDER BY {query_order}{sort.order_by},h.id LIMIT ? OFFSET ?"
        )
        for row in self._sql.execute(sql, (*binds, -1 if limit is None else limit, offset)):
            yield Hit(*row[:10], Hsp(*row[10:]))

    def page(
        self,
        scope: ResultScope,
        sort: HitSort = HitSort.SCORE,
        offset: int = 0,
        limit: int = HIT_PAGE_SIZE,
    ) -> list[Hit]:
        return list(self.each_hit(scope, sort, limit, offset))

    def hit_counts(self, query_ids: Iterable[str]) -> dict[str, int]:
        counts = dict.fromkeys(query_ids, 0)
        sql = (
            "SELECT qid,count(*) FROM hit WHERE qid IN (SELECT value FROM json_each(?))"
            " GROUP BY qid"
        )
        counts.update(self._sql.execute(sql, (json.dumps(list(counts)),)))
        return counts

    def each_hsp(self, query_id: str, subject_id: str) -> Iterator[Hsp]:
        for row in self._sql.execute(HSP_QUERY, (query_id, subject_id)):
            yield Hsp(*row)

    def hsps(self, query_id: str, subject_id: str, offset: int = 0, limit: int = 20) -> list[Hsp]:
        sql = HSP_QUERY + " LIMIT ? OFFSET ?"
        return [Hsp(*r) for r in self._sql.execute(sql, (query_id, subject_id, limit, offset))]

    def selected_subjects(self, scope: ResultScope) -> Iterator[str]:
        where, binds = _scope(scope)
        sql = "SELECT DISTINCT h.sid" + HIT_JOINS + where + " ORDER BY s.ordinal"
        for (subject_id,) in self._sql.execute(sql, binds):
            yield subject_id

    def sequence_fields_present(self) -> bool:
        sql = "SELECT NOT EXISTS(SELECT 1 FROM hsp WHERE qseq IS NULL OR sseq IS NULL)"
        return bool(self._sql.execute(sql).fetchone()[0])

    def query_page(
        self,
        offset: int = 0,
        limit: int = QUERY_PAGE_SIZE,
        filter: str = "",
    ) -> dict[str, Any]:
        _check_page(offset, limit, QUERY_PAGE_SIZE)
        with SequenceReader(self.query) as reader:
            page = reader.page(offset, limit, filter)
            total = reader.count(filter)
        counts = self.hit_counts(item.id for item in page)
        return {
            "rows": [q.to_json() | {"hit_count": counts[q.id]} for q in page],
            "total": total,
            "offset": offset,
            "limit": limit,
            "filter": filter,
        }

    def hit_page(
        self,
        query_id: str,
        offset: int = 0,
        limit: int = HIT_PAGE_SIZE,
        sort: HitSort = HitSort.SCORE,
        filter: str = "",
    ) -> dict[str, Any]:
        _check_page(offset, limit, HIT_PAGE_SIZE)
        with SequenceReader(self.query) as reader:
            query = reader.info(query_id)
        scope = ResultScope(query.id, filter)
        rows = [h.to_json() for h in self.each_hit(scope, sort, limit, offset)]
        return {
            "query": query.to_json(),
            "rows": rows,
            "total": self.count(scope),
            "offset": offset,
            "limit": limit,
            "sort": sort.value,
            "filter": filter,
        }

    def _hit(self, hit_id: int) -> Hit:
        hit = next(self.each_hit(ResultScope(selected=frozenset({hit_id})), limit=1), None)
        if hit is None:
            raise NotFound("Unknown result hit.")
        return hit

    def alignment(
        self,
        hit_id: int,
        program: Program,
        hsp_index: int = 0,
        column: int = 0,
    ) -> dict[str, Any]:
        """One HSP page with signed cursors in the underlying molecules' coordinate units."""
        hit = self._hit(hit_id)
        if column < 0 or not 0 <= hsp_index < hit.hsp_count:
            raise LocalError("Choose an existing HSP and a nonnegative alignment column.")
        (hsp,) = self.hsps(hit.query_id, hit.subject_id, offset=hsp_index, limit=1)
        q, s = hsp.query_sequence, hsp.subject_sequence
        if q is None or s is None:
            raise LocalError("This run did not request alignments.")
        start = min(column, max(0, len(q) - 1))

        def signed_step(step: int, start: int, end: int, frame: int) -> int:
            return -step if end < start or (end == start and frame < 0) else step

        query_step = signed_step(
            program.query_step,
            hsp.query_start,
            hsp.query_end,
            hsp.query_frame,
        )
        subject_step = signed_step(
            program.subject_step, hsp.subject_start, hsp.subject_end, hsp.subject_frame
        )
        hsp.query_sequence = q[start : start + ALIGNMENT_COLUMNS]
        hsp.subject_sequence = s[start : start + ALIGNMENT_COLUMNS]
        return {
            "hit": hit.id,
            "hit_name": hit.subject_name,
            "hsp_index": hsp_index,
            "hsp_count": hit.hsp_count,
            "hsp": hsp.to_json(),
            "offset": start,
            "total_columns": len(q),
            "query_step": query_step,
            "subject_step": subject_step,
            "query_cursor": hsp.query_start + (start - q.count("-", 0, start)) * query_step,
            "subject_cursor": hsp.subject_start + (start - s.count("-", 0, start)) * subject_step,
        }

    def inspect_subject(self, hit_id: int) -> dict[str, Any]:
        hit = self._hit(hit_id)
        with SequenceReader(self.query) as q, SequenceReader(self.subject) as s:
            return {
                "hit": hit.id,
                "query": q.info(hit.query_id, metadata=True).to_json(),
                "subject": s.info(hit.subject_id, metadata=True).to_json(),
                "query_molecule": self.query.manifest.molecule.value,
                "subject_molecule": self.subject.manifest.molecule.value,
            }
