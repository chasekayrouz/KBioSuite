r"""Loopback routes of the Local BLAST Search workspace: the wire contract.

``blueprint(session, desktop)`` is registered by ``kblast.app.create_app`` under
``/api/local``. This docstring is the contract between the page (``local.js``) and the
server; ``tests/kblast/local/wire_examples.json`` holds one example of every body below and
is shared by the page's mock server and the route tests.

1. Conventions
==============

- Every route is under ``/api/local`` and passes the application guard unchanged: loopback
  ``Host``, the ``X-Kblast-Token`` header (value of ``<meta name="kblast-token">``) and
  same-origin. A guard failure is 403 ``{"error": "..."}``.
- Request and response bodies are JSON objects; keys are snake_case. The two exceptions
  are ``provenance`` objects, which are item-format JSON exactly as stored (camelCase:
  ``source``, ``record``, ``originalHeader``?, ``location``?, ``qualifiers``,
  ``recordFields``, ``suppliedTranslation``, ``processingNotes``?), and nothing else.
- Unknown keys in a request body are refused (400). Query-string values are text;
  integers are decimal digits.
- Identifiers: saved items, operations and results are canonical uppercase UUIDs. Sequences
  are ``kb<N>`` (N from 1). Hits are positive integers, unique within one result.
- Times are ISO-8601 UTC with milliseconds and ``Z``. Durations are seconds as numbers.
- Paths are absolute file-system paths as text. Request size is limited to 2 MiB except
  ``POST search``, ``POST library`` and ``POST preview-names`` (64 MiB, because they can
  carry pasted sequences); a larger body is 413 with an error body.
- Text settings are passed to BLAST+ exactly as received: the page trims them first.
- All user-supplied names are untrusted text; the page renders them with ``textContent``.

Status codes
------------

==== ================================================================================
200  A read, or an action that finished inside the request.
202  An operation was started: ``{"operation_id": "<UUID>"}``. Follow it in ``status``.
400  Invalid request: ``{"error": "<sentence>", "details": "<technical text>"?}``.
403  Guard failure (token, host or origin).
404  Unknown saved item, sequence, query or hit: ``{"error": ...}``.
409  One of four refusals, told apart by the extra member (each also has ``error``):
     ``{"busy": {"operation_id", "kind", "stage"}}``: another Local operation is running.
     ``{"conflict": {"role", "id", "name", "in_use"}}``: a save or rename uses a taken name.
     For a save the page asks Replace / Choose another name and, for Replace, resends with
     ``save.replacing`` set to ``conflict.id``; when ``in_use`` is true Replace is impossible
     until the current result is dismissed. A rename never offers Replace.
     ``{"pinned": {"id", "name"}}``: delete, rebuild or replace of an item used by the
     running operation or the current result.
     ``{"holds_result": {"id", "discardable"}}``: a current result blocks the request.
     ``discardable`` true (a search): confirm with the user and resend with
     ``"discard_current": true``. False (toolchain routes): the result must be dismissed.
410  The request named a result that is no longer current:
     ``{"error": ..., "expired": {"result": "<id sent>"}}``. Drop the result view.
413  Request body too large.
==== ================================================================================

Checks run in this order: guard, body shape (400), busy (409), the route's own validation
(400/404), conflict, pinned, holds_result. A failure after 202 is reported in
``status.outcome``, never as an HTTP error.

2. Status
=========

``GET /api/local/status`` -> 200. Cheap (no process, no directory walk, no SQLite). Poll
every 250 ms while ``operation`` is not null, every 1.5 s otherwise. ::

    {
      "desktop": true,            a native window exists (file dialogs available)
      "cores": 12,                logical CPU count, for the Threads hint
      "can_run": true,            supervisor available and toolchain state "ready"
      "blocked": null,            sentence explaining why can_run is false, else null
      "library": {
        "root": "<path>",         the Local root
        "revision": 7,            increases on every Library change; refetch library then
        "busy_workspaces": [],    workspace IDs still leased or awaiting cleanup
        "recovery_diagnostics": []  messages for failed cleanup; show in Library with Refresh
      },
      "supervisor": {"available": true, "message": null},
      "toolchain": {
        "state": "ready",         unchecked | checking | ready | problem | missing
        "source": "shared",       configured | shared | discovered | none
        "detail": "Shared Resources: kblast → blast@2.17.0+:0123456789abcdef",
        "folder": "<path>/bin",   null when no folder was resolved
        "resource": "blast@2.17.0+:0123456789abcdef",    shared source only, else null
        "version": "2.17.0+",     common version token; null before a probe
        "qualified": true,        false for any version other than 2.17.0+
        "message": null,          sentence for the chip and setup card when not ready
        "shared_available": true, a kblast shared-Resources record exists
        "tools": {                always all eight names
          "blastn": {"path": "<path>", "version": "blastn: 2.17.0+", "problem": null},
          "blastp": {...}, "blastx": {...}, "tblastn": {...}, "tblastx": {...},
          "makeblastdb": {...}, "blast_formatter": {...}, "blastdbcmd": {...}
        },
        "supported": {            always all five programs; [] before a probe
          "blastn": ["num_threads", "word_size", "reward", "penalty", "perc_identity",
                     "gapopen", "gapextend", "dust", "soft_masking", "qcov_hsp_perc",
                     "strand"],
          "blastp": [...], "blastx": [...], "tblastn": [...], "tblastx": [...]
        },
        "tasks": {"blastn": "megablast", "blastp": "blastp", "blastx": "blastx",
                  "tblastn": "tblastn", "tblastx": "tblastx"}
      },
      "operation": null,          or the running operation (below)
      "outcome": null,            or the last finished operation (below)
      "result": null,             or the current result (below)
      "close_request": null       or {"reason": "busy" | "result", "ncbi_active": false}
    }

Before the first probe ``toolchain.state`` is ``unchecked``, every tool is
``{"path": null, "version": null, "problem": null}``, ``supported`` lists are empty and
``tasks`` hold each program's documented default; ``source``, ``detail`` and ``folder`` may
already name a source that was resolved without running anything. The page starts
``POST toolchain/check`` the first time the Local tab is opened with state ``unchecked``.
A control for an advanced
setting is shown only when ``definitions.settings.rules[i].flags[program]`` is not null and
is listed in ``toolchain.supported[program]``.

``operation`` (exactly one or null)::

    {"id": "<UUID>", "kind": "search", "stage": "Running blastp",
     "started": "2026-11-25T18:04:05.123Z", "elapsed": 3.21, "cancelling": false,
     "saved": [{"id": "<UUID>", "name": "My queries", "role": "query"}]}

``kind`` is one of ``search``, ``create``, ``rebuild``, ``delete``, ``rename``, ``export``,
``preview``, ``toolchain``, ``dismiss``, ``refresh``. ``stage`` is always one of these exact
strings: ``Preparing search``, ``Importing queries``, ``Importing subjects``, ``Building
subject database``, ``Saving queries``, ``Saving database``, ``Running <program>``,
``Writing CSV``, ``Formatting result index``, ``Indexing hits``, ``Creating Library item``,
``Rebuilding database``, ``Deleting saved item``, ``Renaming saved item``, ``Exporting
<FORMAT>`` (``CSV``, ``TSV``, ``HTML``, ``XML``, ``TEXT``, ``FASTA``, ``SVG``), ``Reading name
preview``, ``Checking BLAST+ executables``, ``Dismissing result``, ``Refreshing Library``,
and after a cancel request ``Cancelling · waiting for owned processes to stop``. ``saved``
lists intentional saves already visible in Library, including a save whose final folder sync failed.
They remain if the operation later fails or is cancelled. There is no percentage.

``outcome`` (the last finished operation; replaced by null when the next one starts)::

    {"operation_id": "<UUID>", "kind": "search",
     "status": "completed",      completed | cancelled | failed
     "message": "Search complete.",
     "details": null,            copyable technical text for a failure, else null
     "finished": "2026-11-25T18:04:09.320Z", "elapsed": 4.2,
     "saved": [],                same shape as operation.saved
     "item": null,               {"id", "name", "role"} for create, rebuild, rename, delete
     "export": null,             {"path", "name", "format"} for a completed export
     "csv": null,                {"path", "name", "rows", "engine_seconds", "backend_warnings"}
     "preview": null}            {"names": ["..."]} (at most 3) for a completed preview

For Create and Rebuild, ``item.backend_warnings`` lists BLAST+ advisories when present.

``message`` by status: a cancelled search reports ``Search cancelled. Items already
saved stay in the Library.``, other cancellations report ``Operation cancelled.``;
failed is the error sentence; completed is ``Search complete.``, ``CSV
complete · <count> row(s) · engine <s.sss> s. No interactive result was kept.`` (zero rows:
``CSV complete · 0 rows (header only). No interactive result was kept.``), ``Export
complete: <file name>``, ``Saved <name>``, ``Rebuilt <name>``, ``Renamed to <name>``,
``Deleted <name>``, ``Name preview ready.``, ``Result dismissed.``, ``Library refreshed.``,
or for a probe ``BLAST+ <version> is ready.`` or the toolchain's problem sentence (a probe
that ran completes even when tools are missing; ``toolchain.state`` tells).

``result`` (the one current result; null after a CSV-only search)::

    {"id": "<UUID>", "program": "blastp",
     "mode": "alignments",       table | alignments | overview
     "has_alignments": true, "has_overview": false,
     "query": {<item summary>}, "subject": {<item summary>},
     "query_count": 10, "subject_count": 46987, "hit_count": 1514, "hsp_count": 2107,
     "query_unit": "aa", "subject_unit": "aa",     aa | nt
     "query_step": 1, "subject_step": 1,           3 for a translated side
     "first_query": "kb1",
     "pinned": ["<UUID>"],       saved items this result keeps in use
     "details": {"program", "task", "version", "arguments": [], "working_directory",
                 "formatter_arguments": [], "query": {<item summary>},
                 "subject": {<item summary>}, "started", "preparation_seconds",
                 "engine_seconds", "formatting_seconds", "indexing_seconds",
                 "first_table_seconds", "backend_warnings": []}}

An *item summary* is ``{"id", "name", "role", "molecule", "created", "sequence_count",
"total_length", "sources": [], "template": {"fields": [], "delimiter"},
"database_version"}``; for an unsaved input ``name`` is its joined source names and the id
is not a Library item.

3. Definitions and preferences
==============================

``GET /api/local/definitions`` -> 200, the static tables of ``models.definitions()``:
programs (molecules, default task, gaps, strand, coordinate steps), molecules, roles, output
modes, name fields and default templates, setting defaults/matrices/rules, row semantics,
export fields (``id``, ``label``, ``level`` both|hits|hsps) and their defaults, export
formats, sorts, page limits, score band thresholds, the metric note and initial stages.
Both default row levels place query_id after query_name and subject_id after subject_name.
The page fetches definitions once per load.

``GET /api/local/preferences`` -> 200 ``{"threads": 1, "protein_template": {"fields": [...],
"delimiter": " | "}, "nucleotide_template": {...}}``.

``POST /api/local/preferences`` with any of those three keys -> 200 with the stored
preferences; 400 for a template with unknown or repeated fields or a multi-line delimiter,
or threads below 1. Immediate, allowed while an operation runs. Changes apply to later
imports; saved items and the current result keep their captured names.

4. Toolchain
============

All three start a ``toolchain`` operation (202), are refused with ``busy`` while another
operation runs and with ``holds_result`` (``discardable`` false) while a result exists, and
with 400 when the supervisor helper is missing.

``POST /api/local/toolchain/check`` (no body): re-resolve the source and probe it.

``POST /api/local/toolchain/folder`` ``{"path": "<directory>"}``: probe that folder; when
the probe finishes (even with problems) it becomes the configured folder and is stored. A
cancelled probe changes nothing. 400 when the path is not an existing directory.

``POST /api/local/toolchain/source`` ``{"source": "shared" | "discover"}``: forget the
configured folder; ``shared`` uses the registered kblast record (400 when there is none),
``discover`` ignores it and searches PATH and the conventional folders. Then probe.

5. Library
==========

``GET /api/local/library`` -> 200::

    {"revision": 7,
     "items": [{<item summary>, "bytes": 103219200, "in_use": false,
                "programs": ["blastp", "blastx"]}],
     "totals": {"query": {"count": 0, "bytes": 0, "accounted": true},
                "database": {"count": 1, "bytes": 103219200, "accounted": true}}}

Items are sorted by name (case-insensitive, digit runs by value). ``bytes`` is the allocated
size of all owned files, or null until it has been measured; it is measured for an item when
an operation changes it and for all items by ``refresh``, never while serving this route.
``accounted`` is false when a total leaves out an unmeasured item. ``programs`` lists the
programs the item can serve in its role.

``POST /api/local/library/refresh`` (no body) -> 202, a ``refresh`` operation that measures
every item.

``POST /api/local/library`` -> 202, a ``create`` operation. Body::

    {"role": "query" | "database", "molecule": "protein" | "nucleotide",
     "input": {"kind": "files", "paths": ["<path>", ...]} | {"kind": "paste", "text": "..."},
     "template": {"fields": [...], "delimiter": " | "},     optional: stored default
     "save": {"name": "Example proteins", "replacing": "<UUID>" | null}}

400 for a saved input, a blank name, an invalid template, or (database role) a toolchain
that is not ready; 409 ``conflict``; 409 ``pinned`` when ``replacing`` names an item in use.

``POST /api/local/library/<id>/rename`` ``{"name": "..."}`` -> 202 (``rename``); 404; 400
blank or multi-line name; 409 ``conflict``. Allowed for an item in use.

``POST /api/local/library/<id>/delete`` (no body) -> 202 (``delete``); 404; 409 ``pinned``.

``POST /api/local/library/<id>/rebuild`` (no body) -> 202 (``rebuild``); 404; 400 for a query
item or a toolchain that is not ready; 409 ``pinned``.

``GET /api/local/library/<id>/sequences?offset=0&limit=100&filter=`` -> 200
``{"item": "<UUID>", "rows": [{"id": "kb1", "ordinal": 1, "name": "...", "length": 412}],
"total": 46987, "offset": 0, "limit": 100, "filter": ""}``. ``offset`` >= 0; ``limit`` 1 to
100 (default 100); ``filter`` is a case-insensitive substring of the name; ``total`` counts
the filtered rows. 400 outside those bounds; 404 unknown item.

``GET /api/local/library/<id>/sequences/<seq>?full=0`` -> 200 ``{"item": "<UUID>", "id":
"kb1", "ordinal": 1, "name": "...", "length": 412, "unit": "aa", "residues": "...",
"truncated": false, "provenance": {...}}``. ``residues`` is the first 10,000 residues and
``truncated`` says whether more exist; ``full=1`` returns the complete sequence (for Copy).
404 unknown item or sequence. Wire names and provenance preserve the original Ctrl-A
separator in redundant FASTA headers. Render the separator as ␁ in visible names, tooltips
and provenance. Use the original name for Copy FASTA.

``POST /api/local/preview-names`` ``{"molecule": "protein" | "nucleotide", "input": {files
or paste}, "template": {...}?}`` -> 202, a ``preview`` operation whose outcome carries
``preview.names``, up to three resolved names. The preview reads at most 8 MiB of input plus
one lookahead byte. If that limit is reached first, display the outcome message
``Name preview stopped at 8 MiB. Import reads the complete input.`` with the available names.

6. Search
=========

``POST /api/local/search`` -> 202 (``search``). Body::

    {"program": "blastn" | "blastp" | "blastx" | "tblastn" | "tblastx",
     "query":   {"input": {files | paste | {"kind": "saved", "id": "<UUID>"}},
                 "template": {...},             optional: stored default for the molecule
                 "save": {"name": "...", "replacing": "<UUID>" | null} | null},
     "subject": {... same shape; a saved input must be a Saved Database ...},
     "settings": {"evalue": "10", "max_targets": 500, "threads": 1, "word_size": "",
                  "matrix": "", "reward": "", "penalty": "", "gap_open": "",
                  "gap_extend": "", "filtering": "default", "soft_masking": "default",
                  "coverage": "", "identity": "", "strand": "both"},
     "mode": "table" | "alignments" | "overview" | "csv",        default alignments
     "csv": {"semantics": "hits" | "hsps", "fields": ["query_name", ...]},    csv mode only
     "csv_destination": "<path>",                                csv mode only
     "discard_current": false,
     "expected_result": "<UUID>"}          optional: the result confirmed for replacement

Every ``settings`` key is optional (defaults as shown; ``threads`` defaults to the stored
preference); the two counts are JSON integers and the rest JSON strings. ``filtering`` is
``default`` | ``yes`` | ``no``; ``soft_masking`` is ``default`` | ``true`` | ``false``;
``strand`` is ``both`` | ``plus`` | ``minus``; ``matrix`` is empty or a listed matrix; a
blank string leaves the installed default in force. ``save`` is ignored for a saved input.

Checked before 202, in order: 400 for a malformed body, a toolchain that is not ready, a
setting BLAST+ would not accept (not a number, percentage outside 0 to 100, a filled setting
whose flag the installed program lacks), CSV mode without destination or with fields that do
not fit the row level, a blank save name, or a saved item of the wrong role or molecule;
404 for an unknown saved item; 409 ``conflict`` (query side first); 409 ``pinned``; 409
``holds_result`` with ``discardable`` true when a result exists and ``discard_current`` is
not true. With ``discard_current`` the previous result stays readable and pinned throughout
input import, database preparation and requested saves. A failure or cancellation during
preparation preserves it. It is dismissed immediately before the new BLAST search runs.
The page also sends ``expected_result`` on a confirmed retry. Under the same lock as search
admission the server returns 410 if that id is no longer current.

An interactive search ends with ``status.result`` set; a CSV-only search ends with
``outcome.csv`` and no result.

``POST /api/local/cancel`` ``{"operation_id": "<UUID>"}`` -> 200 ``{"cancelling": true}``
when that operation is running, ``{"cancelling": false}`` otherwise. Idempotent; never 409.

7. Current result
=================

Every route here takes the result id (``result=<UUID>`` in the query string, ``"result"`` in
a body) and answers 410 when it is not the current result. The read routes work while an
export runs.

``GET /api/local/result/queries?result=&offset=0&limit=200&filter=`` -> 200 ``{"rows":
[{"id": "kb1", "ordinal": 1, "name": "...", "length": 412, "hit_count": 147}], "total": 10,
"offset": 0, "limit": 200, "filter": ""}``. Queries without hits are included with
``hit_count`` 0. ``limit`` 1 to 200 (default 200).

``GET /api/local/result/hits?result=&query=kb1&offset=0&limit=50&sort=score&filter=`` ->
200::

    {"query": {"id": "kb1", "ordinal": 1, "name": "...", "length": 412},
     "rows": [{"id": 12, "query_id": "kb1", "subject_id": "kb5021",
               "subject_name": "...", "max_bit_score": 812.0, "min_evalue": 1e-180,
               "coverage": 98.5, "total_bit_score": 812.0, "hsp_count": 1,
               "best": {"id": 31, "query_id": "kb1", "subject_id": "kb5021",
                        "query_length": 412, "subject_length": 415, "bit_score": 812.0,
                        "raw_score": 2097.0, "evalue": 1e-180, "identity": 96.2,
                        "length": 411, "gaps": 0, "query_start": 1, "query_end": 411,
                        "subject_start": 5, "subject_end": 415, "query_frame": 0,
                        "subject_frame": 0, "identities": 395, "positives": 402}}],
     "total": 147, "offset": 0, "limit": 50, "sort": "score", "filter": ""}

``query`` is required (404 when unknown). ``limit`` 1 to 50 (default 50). ``sort`` is
``score`` (max bits, high first; default), ``evalue`` (low first), ``identity`` (best-HSP
identity, high first), ``coverage`` (high first) or ``name`` (subject name A to Z); each has
that one direction and ties break by hit id. ``filter`` is a case-insensitive substring of
the subject name or id and only narrows display and export scope. ``total`` counts the
filtered hits of the query. ``coverage`` is the union of reported HSP query spans in percent;
``identity``, ``length`` and ``gaps`` of ``best`` describe the best HSP only. Rows never
contain aligned strings. Coordinates are 1-based inclusive; start > end means the reverse
strand.

``GET /api/local/result/alignment?result=&hit=12&hsp=0&column=0`` -> 200::

    {"hit": 12, "hit_name": "...", "hsp_index": 0, "hsp_count": 2,
     "hsp": {<the HSP fields above>, "query_sequence": "MKV-LAAGT",
             "subject_sequence": "MKVALAA-T"},
     "offset": 0, "total_columns": 1804,
     "query_cursor": 1, "subject_cursor": 5, "query_step": 1, "subject_step": 1}

``hsp`` is the 0-based rank among the hit's HSPs (bit score high first, then E-value low
first, then engine order); ``column`` the 0-based first alignment column. The two strings
hold at most 600 columns starting at ``offset`` (``column`` clamped to the last column).
``query_cursor``/``subject_cursor`` are the coordinates of the first residue in the slice;
each non-gap column advances the coordinate by the signed step (3 for a translated side,
negative on the reverse strand). 400 when the result has no alignments (table mode), for a
negative ``column`` or an ``hsp`` outside 0 to ``hsp_count`` - 1; 404 unknown hit.

``GET /api/local/result/subject?result=&hit=12`` -> 200 ``{"hit": 12, "query": {"id",
"ordinal", "name", "length", "provenance": {...}}, "subject": {... same ...},
"query_molecule": "protein", "subject_molecule": "protein"}``. 404 unknown hit.

``GET /api/local/result/sequence?result=&role=query|subject&id=kb1&full=0`` -> 200, the
same body as a Library sequence without ``item``, plus ``"role"``.

``POST /api/local/result/export`` -> 202 (``export``). Body::

    {"result": "<UUID>",
     "format": "csv" | "tsv" | "html" | "xml" | "text" | "fasta" | "svg",
     "scope": {"query_id": "kb1" | null, "filter": "", "selected": [12, 40] | null},
     "options": {"semantics": "hits" | "hsps", "fields": [...]},      csv and tsv only
     "destination": "<path>"}

``scope.query_id`` null means all queries; ``filter`` empty means no text filter;
``selected`` null means no selection restriction (an empty list exports nothing but the
header). The export always covers every matching row, not a page. 400: ``xml`` or ``text``
with any scope restriction (they always export the whole recorded report); ``svg`` unless
the result's mode is ``overview``; invalid options; a destination that is not absolute or
whose folder does not exist, or a file in the managed Library state. ``options`` may be
omitted (hit-summary defaults). CSV and TSV use input query order, then the table's score
order. Hit ties use the stable hit ID, and HSPs within a hit use descending bits, ascending
E-value and engine row order. CSV, TSV, HTML and SVG render Ctrl-A as ␁. Subject FASTA
preserves the original header bytes for reimport. XML and pairwise use the BLAST-facing
title with Ctrl-A rendered as a spaced vertical bar. The file appears only on completion.
A failed or cancelled export
leaves an existing file untouched. ``outcome.export`` then names the file.

``POST /api/local/result/dismiss`` ``{"result": "<UUID>"}`` -> 202 (``dismiss``). The page
confirms with the user first; the server does not ask again.

8. Native pickers and Finder
============================

The dialogs run in the server process (the window's ``create_file_dialog``), so the page
never needs a JavaScript bridge. Each picker also accepts an explicit path instead of
opening a dialog; that is how browser mode (``status.desktop`` false, development and tests)
and dropped files supply paths. Without a window and without an explicit path a picker
answers 400 ("File dialogs are available only in the Kblast window. Enter an absolute path
instead."). A dialog the user cancels is 200 ``{"cancelled": true}``. Pickers are not
operations and are allowed while one runs.

``POST /api/local/pick-files`` ``{"role": "query" | "database", "paths": ["<path>", ...]?}``
-> 200 ``{"files": [{"path": "<path>", "name": "query.fa", "bytes": 4096}]}``. Without
``paths``: a multiple-selection open dialog. With ``paths``: each must be absolute and an
existing, readable regular file (after following links); otherwise 400 naming the entry.
The page appends the returned files to the side's list. The search and create routes check
every path again when they run.

``POST /api/local/pick-folder`` ``{"path": "<directory>"?}`` -> 200 ``{"path":
"<directory>"}``. Used for the BLAST+ folder, followed by ``POST toolchain/folder``.

``POST /api/local/pick-destination`` ``{"format": "csv", "program": "blastp"?, "path":
"<path>"?}`` -> 200 ``{"path": "<path>", "name": "out.csv", "exists": false}``. Without
``path``: a save dialog suggesting ``Kblast-local-<program>-<YYYY-MM-DD>.<extension>``
(``program`` defaults to the current result's; 400 when neither exists). With ``path``: it
must be absolute, not a directory, in an existing folder. ``exists`` lets the page warn
before overwriting a typed path (the native dialog asks by itself).

``POST /api/local/reveal`` ``{"path": "<path>"}`` -> 200 ``{"ok": true}`` and the item is
shown in Finder. Only the Library root and files exported in this session are accepted;
anything else is 400.

9. Closing
==========

When the window is asked to close while Local is busy or holds a result, the server vetoes
the close and sets ``status.close_request`` (``reason`` ``busy`` or ``result``;
``ncbi_active`` true when an NCBI run is also active, which stays resumable). It may also
call ``window.kblastLocal.requestClose()`` in the page as a hint to poll at once; the page
must work from ``status`` alone. The page shows its confirmation dialog and answers:

``POST /api/local/close`` ``{"confirm": false}`` -> 200 ``{"closing": false}``; the request is
forgotten (Keep working).

``POST /api/local/close`` ``{"confirm": true}`` -> 200 ``{"closing": true}``; the server
cancels the running operation, waits up to 10 s for its processes, dismisses the result and
closes the window. In browser mode the same cleanup runs and the answer is ``{"closing":
false}``. With nothing to confirm the window closes without this route.

The only functions the server ever calls in the page are ``window.kblastLocal.requestClose()``
and, when drag-and-drop is enabled, ``window.kblastLocal.filesDropped(role, files)`` with
``files`` shaped as in ``pick-files``.
"""

from datetime import date
from typing import Protocol

from flask import Blueprint, jsonify, request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

from . import models as m
from .session import REVEAL_REFUSED, LocalSession, checked_destination, checked_file

URL_PREFIX = "/api/local"
# Routes whose bodies may carry pasted sequences; they get ``models.PASTE_REQUEST_BYTES``.
PASTE_ROUTES = ("search", "library", "preview-names")
NO_DIALOG = "File dialogs are available only in the Kblast window. Enter an absolute path instead."


class LocalDesktop(Protocol):
    """Native-window services the routes need; ``None`` in browser mode. Implemented beside
    Kblast's existing desktop API in ``kblast.app`` (dialogs run in the server process, as
    Kblast's export dialog already does)."""

    def pick_files(self) -> list[str] | None:
        """Multiple-selection open dialog; ``None`` when cancelled."""
        ...

    def pick_folder(self) -> str | None:
        """Folder dialog; ``None`` when cancelled."""
        ...

    def pick_destination(self, suggested_name: str) -> str | None:
        """Save dialog with a suggested file name; ``None`` when cancelled."""
        ...

    def reveal(self, path: str) -> None:
        """Show a file or folder in Finder."""
        ...

    def close_window(self) -> None:
        """Destroy the window after a confirmed close, from a thread other than the one
        serving the request."""
        ...


def blueprint(session: LocalSession, desktop: LocalDesktop | None) -> Blueprint:
    api = Blueprint("kblast_local", __name__, url_prefix=URL_PREFIX)

    @api.errorhandler(m.LocalError)
    def local_error(exc):
        return jsonify(exc.to_json()), exc.status

    @api.errorhandler(OSError)
    def io_error(exc):
        return jsonify(error="Could not access the local file or folder.", details=str(exc)), 400

    def body(allowed=(), required=()):
        try:
            data = request.get_json() if request.get_data() else {}
        except (BadRequest, UnsupportedMediaType) as exc:
            raise m.LocalError("Send a JSON object in the request body.") from exc
        m._object(data, "The request", allowed)
        if missing := set(required).difference(data):
            raise m.LocalError(f"The request is missing {min(missing)}.")
        return data

    def start(kind, data):
        return jsonify(operation_id=session.start(kind, data)), 202

    def native():
        if desktop is None:
            raise m.LocalError(NO_DIALOG)
        return desktop

    def number(key, default=None):
        value = request.args.get(key)
        if value is None and default is not None:
            return default
        if (
            not value
            or not value.isascii()
            or not value.isdecimal()
            or len(value) > 19
            or int(value) > (1 << 63) - 1
        ):
            raise m.LocalError(f"{key} must be a nonnegative integer.")
        return int(value)

    def full():
        value = request.args.get("full", "0")
        if value not in ("0", "1"):
            raise m.LocalError("full must be 0 or 1.")
        return value == "1"

    @api.get("/status")
    def status():
        return jsonify(session.snapshot())

    @api.get("/definitions")
    def definitions():
        return jsonify(m.definitions())

    @api.get("/preferences")
    def preferences():
        return jsonify(session.preferences())

    @api.post("/preferences")
    def update_preferences():
        return jsonify(
            session.update_preferences(body(("threads", "protein_template", "nucleotide_template")))
        )

    @api.post("/toolchain/check")
    def check():
        return start(m.OperationKind.TOOLCHAIN, body())

    @api.post("/toolchain/folder")
    def folder():
        return start(m.OperationKind.TOOLCHAIN, body(("path",), ("path",)))

    @api.post("/toolchain/source")
    def source():
        return start(m.OperationKind.TOOLCHAIN, body(("source",), ("source",)))

    @api.get("/library")
    def listing():
        return jsonify(session.library_listing())

    @api.post("/library/refresh")
    def refresh():
        return start(m.OperationKind.REFRESH, body())

    @api.post("/library")
    def create():
        return start(
            m.OperationKind.CREATE,
            body(
                ("role", "molecule", "input", "template", "save"),
                ("role", "molecule", "input", "save"),
            ),
        )

    @api.post("/library/<id>/rename")
    def rename(id):
        return start(m.OperationKind.RENAME, body(("name",), ("name",)) | {"id": id})

    @api.post("/library/<id>/delete")
    def delete(id):
        return start(m.OperationKind.DELETE, body() | {"id": id})

    @api.post("/library/<id>/rebuild")
    def rebuild(id):
        return start(m.OperationKind.REBUILD, body() | {"id": id})

    @api.get("/library/<id>/sequences")
    def sequences(id):
        return jsonify(
            session.library_sequences(
                id,
                number("offset", 0),
                number("limit", m.SEQUENCE_PAGE_SIZE),
                request.args.get("filter", ""),
            )
        )

    @api.get("/library/<id>/sequences/<seq>")
    def sequence(id, seq):
        return jsonify(session.library_sequence(id, seq, full()))

    @api.post("/preview-names")
    def preview():
        return start(
            m.OperationKind.PREVIEW, body(("molecule", "input", "template"), ("molecule", "input"))
        )

    @api.post("/search")
    def search():
        keys = (
            "program",
            "query",
            "subject",
            "settings",
            "mode",
            "csv",
            "csv_destination",
            "discard_current",
            "expected_result",
        )
        return start(m.OperationKind.SEARCH, body(keys, ("program", "query", "subject")))

    @api.post("/cancel")
    def cancel():
        id = body(("operation_id",), ("operation_id",))["operation_id"]
        if not m.is_uuid(id):
            raise m.LocalError("Choose a valid operation identifier.")
        return jsonify(cancelling=session.cancel(id))

    @api.get("/result/queries")
    def queries():
        return jsonify(
            session.result_queries(
                request.args.get("result"),
                number("offset", 0),
                number("limit", m.QUERY_PAGE_SIZE),
                request.args.get("filter", ""),
            )
        )

    @api.get("/result/hits")
    def hits():
        return jsonify(
            session.result_hits(
                request.args.get("result"),
                request.args.get("query"),
                number("offset", 0),
                number("limit", m.HIT_PAGE_SIZE),
                request.args.get("sort", "score"),
                request.args.get("filter", ""),
            )
        )

    @api.get("/result/alignment")
    def alignment():
        return jsonify(
            session.result_alignment(
                request.args.get("result"), number("hit"), number("hsp", 0), number("column", 0)
            )
        )

    @api.get("/result/subject")
    def subject():
        return jsonify(session.result_subject(request.args.get("result"), number("hit")))

    @api.get("/result/sequence")
    def result_sequence():
        return jsonify(
            session.result_sequence(
                request.args.get("result"), request.args.get("role"), request.args.get("id"), full()
            )
        )

    @api.post("/result/export")
    def export():
        return start(
            m.OperationKind.EXPORT,
            body(
                ("result", "format", "scope", "options", "destination"),
                ("result", "format", "destination"),
            ),
        )

    @api.post("/result/dismiss")
    def dismiss():
        return start(m.OperationKind.DISMISS, body(("result",), ("result",)))

    @api.post("/pick-files")
    def pick_files():
        data = body(("role", "paths"), ("role",))
        m._choice(m.Role, data["role"], "The role")
        if "paths" in data:
            paths = data["paths"]
        else:
            paths = native().pick_files()
            if not paths:
                return jsonify(cancelled=True)
        files = m.input_from_json({"kind": "files", "paths": paths})
        return jsonify(
            files=[
                {"path": str(p), "name": p.name, "bytes": checked_file(p).stat().st_size}
                for p in files.paths
            ]
        )

    @api.post("/pick-folder")
    def pick_folder():
        data = body(("path",))
        choice = data.get("path")
        if "path" not in data:
            choice = native().pick_folder()
            if choice is None:
                return jsonify(cancelled=True)
        path = m.absolute_path(choice, "The BLAST+ folder")
        if not path.is_dir():
            raise m.LocalError("Choose an existing BLAST+ folder.")
        return jsonify(path=str(path))

    @api.post("/pick-destination")
    def pick_destination():
        data = body(("format", "path", "program"), ("format",))
        fmt = m._choice(m.ExportFormat, data["format"], "The export format")
        program = (
            m._choice(m.Program, data["program"], "The program") if "program" in data else None
        )
        choice = data.get("path")
        if "path" not in data:
            dialog = native()
            if program is None:
                result = session.snapshot()["result"]
                if not result:
                    raise m.LocalError("Choose a program before selecting a destination.")
                program = m.Program(result["program"])
            choice = dialog.pick_destination(fmt.suggested_name(program, date.today().isoformat()))
            if choice is None:
                return jsonify(cancelled=True)
        path = checked_destination(choice, session.root)
        return jsonify(path=str(path), name=path.name, exists=path.exists())

    @api.post("/reveal")
    def reveal():
        path = m.absolute_path(body(("path",), ("path",))["path"], "The item")
        if not session.revealable(path):
            raise m.LocalError(REVEAL_REFUSED)
        native().reveal(str(path))
        return jsonify(ok=True)

    @api.post("/close")
    def close():
        confirm = body(("confirm",), ("confirm",))["confirm"]
        if type(confirm) is not bool:
            raise m.LocalError("confirm must be a boolean.")
        if not confirm:
            session.decline_close()
            return jsonify(closing=False)
        session.shutdown()
        if desktop:
            desktop.close_window()
        return jsonify(closing=desktop is not None)

    return api
