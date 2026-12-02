"""Exports of the current result and the bounded-memory CSV-only stream.

Ports ``reference Exports.swift:51-85`` (field values), ``:147-236`` (CSV stream),
``:255-372`` (export dispatch and on-demand sequence fields), ``:373-502`` (metric note,
score colors, HTML and SVG) and ``reference Support.swift:176-180`` (HTML escaping).

Every export is published through ``workspace.atomic_export``: nothing appears at the
destination until the producer has finished, and a failure or cancellation leaves an
existing destination untouched. Exports cover every matching row of their scope, never just
a visible page. Names and annotations are untrusted text and are escaped in HTML and SVG.
Reports contain no workspace or Library path.

``engine`` imports this module for the CSV-only stream, so the engine types used in
signatures here are imported for type checking only.
"""

import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, closing
from itertools import chain, groupby
from operator import attrgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from .models import (
    METRIC_NOTE,
    ORIENTATION_NOTES,
    Cancellation,
    Dataset,
    DelimitedOptions,
    ExportField,
    ExportFormat,
    LocalError,
    OutputMode,
    ResultScope,
    RowSemantics,
    SequenceInfo,
)
from .results import ID_MISMATCH, BitScoreSum, Hit, Hsp, ResultIndex, parse_hsp, tabular_format
from .sequences import Lines, SequenceReader, TextWriter, cancellable, connect
from .workspace import Workspace, atomic_export

if TYPE_CHECKING:
    from .engine import CurrentResult, Engine
    from .process import CommandRunner
    from .toolchain import Toolchain

REPORT_TITLE = "Kblast Local BLAST report"  # HTML ``<title>``
REPORT_HEADING = "Kblast Local BLAST"  # HTML ``<h1>``
OVERVIEW_TITLE = "Kblast Local BLAST query overviews"  # SVG ``<title>``
# Bit-score colors of exported overviews, highest band first; below the last is the
# default. The on-screen overview uses the same thresholds (``models.SCORE_BAND_BITS``) with
# the page's own colors.
SCORE_COLORS = ((200, "#c83942"), (80, "#a446b0"), (50, "#269c66"), (40, "#347bc4"))
DEFAULT_SCORE_COLOR = "#747b88"
FASTA_WIDTH = 80
# Working files of a table-only export that needs aligned strings; removed afterwards.
DETAIL_TABULAR_NAME = "export-alignments.tsv"
DETAIL_INDEX_NAME = "export-alignments.sqlite"
COVERAGE_NAME = "coverage.sqlite"  # CSV-only stream: ``span(lo INTEGER, hi INTEGER)``
WHOLE_RUN_SCOPE = (
    "Standard BLAST XML and raw pairwise reports export all recorded queries and hits. "
    "Choose All queries and clear filtering/selection scope."
)
NO_OVERVIEW = "This run did not request a graphical overview."
_INVALID_MARKUP_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def format_number(value: float) -> str:
    """Text of a floating-point value as the reference prints it: the shortest text that
    round-trips, ``repr(float(value))`` (``50.0``, ``98.5``, ``1e-10``, ``1e-05``,
    ``1e+16``, ``0.0001``); these six were confirmed against the reference runtime on
    2026-11-25. Used wherever the reference interpolates a ``Double``
    (``reference Exports.swift:60-81,417,428,465-468``). Parity tests assert the rule
    rather than assume it."""
    return repr(float(value))


# Enum names mirror the underlying attribute names except for the three "best" fields.
_HIT_FIELDS = {
    ExportField.QUERY_NAME,
    ExportField.QUERY_ID,
    ExportField.SUBJECT_NAME,
    ExportField.SUBJECT_ID,
    ExportField.MAX_BIT_SCORE,
    ExportField.MIN_EVALUE,
    ExportField.COVERAGE,
    ExportField.TOTAL_BIT_SCORE,
    ExportField.HSP_COUNT,
}
_BEST_FIELDS = {
    ExportField.BEST_IDENTITY: "identity",
    ExportField.BEST_LENGTH: "length",
    ExportField.BEST_GAPS: "gaps",
}


def field_value(field: ExportField, hit: Hit, hsp: Hsp | None = None) -> str:
    if field in _BEST_FIELDS:
        value = getattr(hit.best, _BEST_FIELDS[field])
    else:
        source = hit if field in _HIT_FIELDS else (hsp or hit.best)
        value = getattr(source, field.name.lower())
    if field in (ExportField.QUERY_NAME, ExportField.SUBJECT_NAME):
        return value.replace("\x01", "␁")
    if isinstance(value, float):
        return format_number(value)
    return "" if value is None else str(value)


def score_color(bits: float) -> str:
    return next(
        (color for threshold, color in SCORE_COLORS if bits >= threshold), DEFAULT_SCORE_COLOR
    )


def html_escape(text: str) -> str:
    # A single-line FASTA name can still contain controls forbidden by XML 1.0.
    text = _INVALID_MARKUP_TEXT.sub("\ufffd", text.replace("\x01", "␁"))
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _row(options: DelimitedOptions, hit: Hit, hsp: Hsp | None = None) -> str:
    return options.row(field_value(field, hit, hsp) for field in options.fields)


def _summary(
    hit: Hit,
    hsps: Iterable[Hsp],
    spans: sqlite3.Connection,
    cancel: Cancellation,
) -> None:
    scores = BitScoreSum()
    for hsp in hsps:
        hit.hsp_count += 1
        scores.step(hsp.bit_score)
        hit.min_evalue = min(hit.min_evalue, hsp.evalue)
        if (hsp.bit_score, -hsp.evalue) > (hit.best.bit_score, -hit.best.evalue):
            hit.best = hsp
            hit.max_bit_score = hsp.bit_score
        lo, hi = sorted((hsp.query_start, hsp.query_end))
        spans.execute("INSERT INTO span VALUES (?,?)", (lo, hi))

    hit.total_bit_score = scores.finalize()
    covered = end = 0
    for lo, hi in spans.execute("SELECT lo,hi FROM span ORDER BY lo,hi"):
        cancel.check()
        covered += max(0, hi - max(lo - 1, end))
        end = max(end, hi)
    hit.coverage = min(100.0, 100.0 * covered / hit.best.query_length)
    spans.execute("DELETE FROM span")


def csv_stream(
    tabular: Path,
    query: Dataset,
    subject: Dataset,
    options: DelimitedOptions,
    destination: Path,
    workspace: Workspace,
    cancel: Cancellation,
) -> int:
    """Stream direct BLAST query groups in input order. Spool only the current query's
    chosen fields and sort keys to disk, so ties and HSP ordering match the hit table."""
    options.validate()
    rows = 0

    def write(partial: Path) -> None:
        nonlocal rows
        with ExitStack() as files:
            queries = files.enter_context(SequenceReader(query))
            subjects = files.enter_context(SequenceReader(subject))
            output = files.enter_context(closing(TextWriter(partial)))
            lines = files.enter_context(closing(Lines(tabular, cancel)))
            folder = files.enter_context(TemporaryDirectory(dir=workspace.path))
            spool = files.enter_context(closing(connect(Path(folder) / COVERAGE_NAME)))
            files.enter_context(cancellable(spool, cancel))
            summaries = options.semantics is RowSemantics.HITS
            spool.executescript(
                "CREATE TABLE hit(sid TEXT PRIMARY KEY, bits REAL, record TEXT);"
                "CREATE INDEX hit_order ON hit(bits DESC,sid);"
                "CREATE TABLE detail(sid TEXT,bits REAL,evalue REAL,record TEXT);"
                "CREATE INDEX detail_order ON detail(sid,bits DESC,evalue);"
                "CREATE TABLE span(lo INTEGER,hi INTEGER);"
                "CREATE INDEX span_order ON span(lo,hi); BEGIN"
            )
            output.write(options.header)
            data = (line for line in lines if line and not line.startswith("#"))
            parsed = (parse_hsp(line, i) for i, line in enumerate(data, 1))
            for qid, query_group in groupby(parsed, attrgetter("query_id")):
                q = queries.info(qid)
                for sid, group in groupby(query_group, attrgetter("subject_id")):
                    remaining = iter(group)
                    first = next(remaining)
                    s = subjects.info(sid)
                    if q.id != qid or s.id != sid:
                        raise LocalError(ID_MISMATCH)
                    hit = Hit(0, qid, sid, q.name, s.name, first.bit_score, first.evalue,
                              0.0, 0.0, 0, first)
                    hsps = chain((first,), remaining)
                    record = None
                    if summaries:
                        _summary(hit, hsps, spool, cancel)
                        record = _row(options, hit)
                    else:
                        for hsp in hsps:
                            hit.max_bit_score = max(hit.max_bit_score, hsp.bit_score)
                            spool.execute("INSERT INTO detail VALUES (?,?,?,?)",
                                          (sid, hsp.bit_score, hsp.evalue, _row(options, hit, hsp)))
                    spool.execute("INSERT INTO hit VALUES (?,?,?)",
                                  (sid, hit.max_bit_score, record))

                ordered = ("SELECT record FROM hit ORDER BY bits DESC,sid" if summaries else
                           "SELECT d.record FROM hit h JOIN detail d USING(sid) "
                           "ORDER BY h.bits DESC,h.sid,d.bits DESC,d.evalue,d.rowid")
                for (record,) in spool.execute(ordered):
                    cancel.check()
                    output.write(record)
                    rows += 1
                spool.execute("DELETE FROM hit")
                if not summaries:
                    spool.execute("DELETE FROM detail")
            output.finish()

    atomic_export(destination, workspace, cancel, write)
    return rows


def _format_archive(
    tools: Toolchain,
    runner: CommandRunner,
    archive: Path,
    workspace: Workspace,
    targets: int,
    outfmt: str,
    path: Path,
    cancel: Cancellation,
) -> None:
    args = ["-archive", str(archive), "-outfmt", outfmt, "-out", str(path)]
    if outfmt == "0":
        args += ["-num_descriptions", str(targets), "-num_alignments", str(targets)]
    else:
        args += ["-max_target_seqs", str(max(1, targets))]
    runner.run(tools.executable("blast_formatter"), args, workspace=workspace, cancel=cancel)


def _delimited(
    writer: TextWriter,
    index: ResultIndex,
    scope: ResultScope,
    options: DelimitedOptions,
    cancel: Cancellation,
) -> None:
    writer.write(options.header)
    for hit in index.each_hit(scope, group_queries=True):
        cancel.check()
        if options.semantics is RowSemantics.HITS:
            writer.write(_row(options, hit))
        else:
            for hsp in index.each_hsp(hit.query_id, hit.subject_id):
                cancel.check()
                writer.write(_row(options, hit, hsp))


def _fasta(
    result: CurrentResult,
    index: ResultIndex,
    writer: TextWriter,
    scope: ResultScope,
    cancel: Cancellation,
) -> None:
    with SequenceReader(result.subject) as reader:
        for sid in index.selected_subjects(scope):
            cancel.check()
            info = reader.info(sid)
            sequence = reader.sequence(info)
            writer.write(f">{info.name}\n")
            for start in range(0, len(sequence), FASTA_WIDTH):
                cancel.check()
                writer.write(sequence[start : start + FASTA_WIDTH] + "\n")


def _queries(reader: SequenceReader, scope: ResultScope) -> Iterator[SequenceInfo]:
    if scope.query_id is None:
        yield from reader.each()
    else:
        yield reader.info(scope.query_id)


def _svg_height(hits: int) -> int:
    return max(90, 80 + hits * 24)


def _overview(
    writer: TextWriter,
    query: SequenceInfo,
    index: ResultIndex,
    scope: ResultScope,
    hits: int,
    cancel: Cancellation,
) -> None:
    height = _svg_height(hits)
    writer.write(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="{height}" '
        f'viewBox="0 0 1000 {height}" role="img"><title>{html_escape(query.name)}'
        f' — all reported HSP spans</title><rect width="1000" height="{height}" fill="white"/>'
        f'<text x="20" y="20" font-family="sans-serif" font-size="13">Query 1–{query.length}. '
        "Bit score: gray &lt;40, blue 40–&lt;50, green 50–&lt;80, purple 80–&lt;200, red ≥200"
        '</text><line x1="280" x2="975" y1="40" y2="40" stroke="#333"/>'
    )
    for i, hit in enumerate(index.each_hit(scope)):
        cancel.check()
        y = 65 + i * 24
        name = html_escape(hit.subject_name)
        writer.write(
            f'<text x="20" y="{y}" font-family="sans-serif" font-size="12">'
            f"<title>{name}</title>{html_escape(hit.subject_name[:32])}</text>"
        )
        for hsp in index.each_hsp(hit.query_id, hit.subject_id):
            cancel.check()
            lo, hi = sorted((hsp.query_start, hsp.query_end))
            x = 280 + (lo - 1) / query.length * 695
            width = max(1.0, (hi - lo + 1) / query.length * 695)
            writer.write(
                f'<rect x="{x}" y="{y - 10}" width="{width}" height="10" '
                f'fill="{score_color(hsp.bit_score)}"><title>{name}: query {hsp.query_start}'
                f"→{hsp.query_end}, frame {hsp.query_frame}; {hsp.bit_score} bits</title></rect>"
            )
    writer.write("</svg>")


def _svg(
    result: CurrentResult,
    index: ResultIndex,
    writer: TextWriter,
    scope: ResultScope,
    cancel: Cancellation,
) -> None:
    with SequenceReader(result.query) as reader:
        height = 0
        for query in _queries(reader, scope):
            cancel.check()
            height += _svg_height(index.count(scope.for_query(query.id))) + 35
        height = max(1, height)
        writer.write(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="{height}" '
            f'viewBox="0 0 1000 {height}"><title>{OVERVIEW_TITLE}</title>'
            f'<rect width="1000" height="{height}" fill="white"/>'
        )
        y = 0
        for query in _queries(reader, scope):
            cancel.check()
            current = scope.for_query(query.id)
            hits = index.count(current)
            writer.write(
                f'<g transform="translate(0,{y})"><text x="20" y="20" '
                f'font-family="sans-serif" font-size="14">{html_escape(query.name)}'
                '</text><g transform="translate(0,30)">'
            )
            _overview(writer, query, index, current, hits, cancel)
            writer.write("</g></g>")
            y += _svg_height(hits) + 35
        writer.write("</svg>")


def _html(
    result: CurrentResult,
    index: ResultIndex,
    writer: TextWriter,
    scope: ResultScope,
    cancel: Cancellation,
) -> None:
    details = result.details
    writer.write(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>{REPORT_TITLE}</title><style>"
        "html{background:white;color-scheme:light}body{font:14px system-ui;color:#243347;"
        "max-width:1200px;margin:40px auto;padding:0 24px}table{border-collapse:collapse;"
        "width:100%}th,td{text-align:left;padding:9px;border-bottom:1px solid #dbe2eb;"
        "overflow-wrap:anywhere}th,pre{background:#edf3f8}pre{overflow:auto;padding:16px}"
        "section{margin:40px 0}svg{max-width:100%;height:auto}</style></head>"
        f"<body><h1>{REPORT_HEADING}</h1><p>{html_escape(details.version)} · task "
        f"{html_escape(details.task)} · {html_escape(details.started)}</p>"
        f"<p>{METRIC_NOTE} {ORIENTATION_NOTES[details.program]}</p>"
        f"<p>Scope: {'all queries' if scope.query_id is None else 'current query'}; "
        f"text filter: {html_escape(scope.filter)}; "
        f"{'all matching hits' if scope.selected is None else 'selected hits'}. "
        f"Sections: {result.mode.label}.</p>"
    )
    with SequenceReader(result.query) as reader:
        for query in _queries(reader, scope):
            cancel.check()
            current = scope.for_query(query.id)
            hits = index.count(current)
            writer.write(
                f"<section><h2>{html_escape(query.name)}</h2><p>{html_escape(query.id)} · "
                f"{query.length} {result.query.manifest.molecule.unit} · "
                f"{hits} matching subject hits</p>"
            )
            if result.mode is OutputMode.OVERVIEW:
                _overview(writer, query, index, current, hits, cancel)
            writer.write(
                "<table><thead><tr><th>Subject</th><th>Max bits</th><th>Min E-value</th>"
                "<th>Coverage %</th><th>Best HSP identity %</th><th>Best length</th>"
                "<th>Best gaps</th><th>HSPs</th></tr></thead><tbody>"
            )
            for hit in index.each_hit(current):
                cancel.check()
                writer.write(
                    f"<tr><td>{html_escape(hit.subject_name)} <small>{html_escape(hit.subject_id)}"
                    f"</small></td><td>{hit.max_bit_score}</td><td>{hit.min_evalue}</td>"
                    f"<td>{hit.coverage}</td><td>{hit.best.identity}</td><td>{hit.best.length}</td>"
                    f"<td>{hit.best.gaps}</td><td>{hit.hsp_count}</td></tr>"
                )
            writer.write("</tbody></table>")
            if result.mode.has_alignments:
                for hit in index.each_hit(current):
                    cancel.check()
                    writer.write(f"<h3>{html_escape(hit.subject_name)}</h3>")
                    for h in index.each_hsp(hit.query_id, hit.subject_id):
                        cancel.check()
                        writer.write(
                            f"<p>HSP: {h.bit_score} bits; E={h.evalue}; identity {h.identity}%; "
                            f"length {h.length}; gaps {h.gaps}. Query {h.query_start} → "
                            f"{h.query_end}, frame {h.query_frame}; subject {h.subject_start} → "
                            f"{h.subject_end}, frame {h.subject_frame}.</p>"
                            f"<pre>Query   {html_escape(h.query_sequence or '')}\n"
                            f"Subject {html_escape(h.subject_sequence or '')}</pre>"
                        )
            writer.write("</section>")
    arguments = html_escape(" ".join(details.report_arguments()))
    writer.write(f"<h2>Search parameters</h2><pre>{arguments}</pre></body></html>")


def export(
    result: CurrentResult,
    engine: Engine,
    format: ExportFormat,
    destination: Path,
    scope: ResultScope,
    options: DelimitedOptions,
    cancel: Cancellation,
) -> None:
    """Publish one complete export of the current result through a recorded partial."""
    if format is ExportFormat.SVG and result.mode is not OutputMode.OVERVIEW:
        raise LocalError(NO_OVERVIEW)
    if format.whole_run and scope.restricted:
        raise LocalError(WHOLE_RUN_SCOPE)
    if format.delimited:
        options = options.with_delimiter(format.delimiter)
        options.validate()

    def format_archive(outfmt: str, path: Path) -> None:
        engine.validate_database(result.subject)
        _format_archive(
            engine.tools,
            engine.runner,
            result.archive,
            result.workspace,
            result.subject.manifest.sequence_count,
            outfmt,
            path,
            cancel,
        )

    def write(partial: Path) -> None:
        if format.whole_run:
            outfmt = "0" if format is ExportFormat.TEXT else "5"
            format_archive(outfmt, partial)
            return

        with ExitStack() as files:
            output = files.enter_context(closing(TextWriter(partial)))
            if format.delimited and options.needs_sequences and not result.mode.has_alignments:
                folder = Path(files.enter_context(TemporaryDirectory(dir=result.workspace.path)))
                tabular = folder / DETAIL_TABULAR_NAME
                format_archive(tabular_format(True), tabular)
                index = files.enter_context(
                    ResultIndex(
                        folder / DETAIL_INDEX_NAME, result.query, result.subject, create=True
                    )
                )
                index.ingest(tabular, True, cancel)
            else:
                index = files.enter_context(result.index())
            files.enter_context(index.cancellable(cancel))
            if format.delimited:
                _delimited(output, index, scope, options, cancel)
            elif format is ExportFormat.FASTA:
                _fasta(result, index, output, scope, cancel)
            elif format is ExportFormat.HTML:
                _html(result, index, output, scope, cancel)
            elif format is ExportFormat.SVG:
                _svg(result, index, output, scope, cancel)
            output.finish()

    atomic_export(destination, result.workspace, cancel, write)
