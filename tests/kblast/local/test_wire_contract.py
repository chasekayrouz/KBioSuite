"""The shared wire examples agree with the models and with the route contract text.

``wire_examples.json`` is what the page's mock server and the route tests both use, so its
model-derived parts are pinned here and its shapes are checked for internal consistency.
"""

import json
import os
import re
import stat
from pathlib import Path

import pytest

from kblast.local import engine, models, process, results, routes, session, textrules, toolchain
from kblast.local.models import LocalError
from kblast.local.workspace import ensure_directory

EXAMPLES = json.loads((Path(__file__).parent / "wire_examples.json").read_text(encoding="utf-8"))
STATUS, REQUESTS, RESPONSES = EXAMPLES["status"], EXAMPLES["requests"], EXAMPLES["responses"]
CONTRACT = " ".join(routes.__doc__.split())
TOP_LEVEL = {
    "desktop", "cores", "can_run", "blocked", "library", "supervisor", "toolchain", "operation",
    "outcome", "result", "close_request",
}
TOOLCHAIN_KEYS = {
    "state", "source", "detail", "folder", "resource", "version", "qualified", "message",
    "shared_available", "tools", "supported", "tasks",
}
OPERATION_KEYS = {"id", "kind", "stage", "started", "elapsed", "cancelling", "saved"}
OUTCOME_KEYS = {
    "operation_id", "kind", "status", "message", "details", "finished", "elapsed", "saved",
    "item", "export", "csv", "preview",
}
RESULT_KEYS = {
    "id", "program", "mode", "has_alignments", "has_overview", "query", "subject",
    "query_count", "subject_count", "hit_count", "hsp_count", "query_unit", "subject_unit",
    "query_step", "subject_step", "first_query", "pinned", "details",
}
FIXED_STAGES = {value for name, value in vars(models).items() if name.startswith("STAGE_")}
ALL_STAGES = (
    FIXED_STAGES
    | {models.stage_running(p) for p in models.Program}
    | {models.stage_exporting(f) for f in models.ExportFormat}
)
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")


def walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def test_definitions_example_is_generated_from_the_models():
    assert EXAMPLES["definitions"] == json.loads(json.dumps(models.definitions()))
    definitions = models.definitions()
    assert [p["id"] for p in definitions["programs"]] == [p.value for p in models.Program]
    assert definitions["limits"] == {
        "hits": 50, "queries": 200, "alignment_columns": 600, "sequences": 100,
        "preview_residues": 10_000, "preview_names": 3, "paste_request_bytes": 67_108_864,
    }
    assert [m["id"] for m in definitions["modes"] if m["default"]] == ["alignments"]
    assert definitions["settings"]["defaults"]["evalue"] == "10"
    assert definitions["score_band_bits"] == [40, 50, 80, 200]
    flags = {rule["name"]: rule["flags"] for rule in definitions["settings"]["rules"]}
    assert flags["filtering"] == {
        "blastn": "dust", "blastp": "seg", "blastx": "seg", "tblastn": "seg", "tblastx": "seg",
    }
    assert flags["strand"]["blastp"] is None and flags["strand"]["tblastx"] == "strand"
    assert flags["gap_open"]["tblastx"] is None


@pytest.mark.parametrize("name", sorted(STATUS))
def test_every_status_example_has_the_complete_snapshot_shape(name):
    snapshot = STATUS[name]
    assert set(snapshot) == TOP_LEVEL
    assert set(snapshot["library"]) == {"root", "revision", "busy_workspaces", "recovery_diagnostics"}
    assert set(snapshot["supervisor"]) == {"available", "message"}
    tools = snapshot["toolchain"]
    assert set(tools) == TOOLCHAIN_KEYS
    assert tools["state"] in set(models.ToolchainState)
    assert tools["source"] in set(models.ToolchainSourceKind)
    assert tuple(tools["tools"]) == toolchain.TOOLS
    assert all(set(tool) == {"path", "version", "problem"} for tool in tools["tools"].values())
    assert list(tools["supported"]) == [p.value for p in models.Program]
    assert all(set(flags) <= set(models.SETTING_FLAGS) for flags in tools["supported"].values())
    assert list(tools["tasks"]) == [p.value for p in models.Program]
    ready = snapshot["supervisor"]["available"] and tools["state"] == "ready"
    assert snapshot["can_run"] is ready
    assert (snapshot["blocked"] is None) is ready
    operation, outcome, result = snapshot["operation"], snapshot["outcome"], snapshot["result"]
    if operation:
        assert set(operation) == OPERATION_KEYS
        assert operation["kind"] in set(models.OperationKind)
        assert operation["stage"] in ALL_STAGES
        assert TIMESTAMP.fullmatch(operation["started"])
        assert models.is_uuid(operation["id"])
        assert outcome is None  # an outcome is cleared when the next operation starts
        assert operation["cancelling"] is (operation["stage"] == models.STAGE_CANCELLING)
    if outcome:
        assert set(outcome) == OUTCOME_KEYS
        assert outcome["kind"] in set(models.OperationKind)
        assert outcome["status"] in set(models.OutcomeStatus)
        assert TIMESTAMP.fullmatch(outcome["finished"])
        assert outcome["message"]
    if result:
        assert set(result) == RESULT_KEYS
        assert result["mode"] in ("table", "alignments", "overview")
        assert models.is_uuid(result["id"]) and models.is_sequence_id(result["first_query"])
    if snapshot["close_request"]:
        assert set(snapshot["close_request"]) == {"reason", "ncbi_active"}
        assert snapshot["close_request"]["reason"] in ("busy", "result")
    for saved in (operation or {}).get("saved", []) + (outcome or {}).get("saved", []):
        assert set(saved) == {"id", "name", "role"}


def test_status_examples_cover_every_state_the_page_must_render():
    states = {s["toolchain"]["state"] for s in STATUS.values()}
    assert states == set(models.ToolchainState)
    assert {s["outcome"]["status"] for s in STATUS.values() if s["outcome"]} == set(
        models.OutcomeStatus
    )
    assert STATUS["unchecked"]["toolchain"]["tools"]["blastp"] == {
        "path": None, "version": None, "problem": None,
    }
    assert STATUS["unchecked"]["toolchain"]["supported"]["blastp"] == []
    assert STATUS["unchecked"]["toolchain"]["tasks"]["blastn"] == "megablast"
    assert STATUS["supervisor_missing"]["supervisor"]["message"] == process.SUPERVISOR_MISSING
    assert STATUS["browser_mode"]["desktop"] is False
    assert STATUS["cancelled"]["outcome"]["message"] == models.SEARCH_CANCELLED_MESSAGE
    assert STATUS["cancelled"]["outcome"]["saved"]  # completed saves survive a cancel
    assert STATUS["result"]["outcome"]["message"] == session.SEARCH_COMPLETE
    assert STATUS["csv_completed"]["result"] is None
    csv = STATUS["csv_completed"]["outcome"]["csv"]
    assert STATUS["csv_completed"]["outcome"]["message"] == session.CSV_COMPLETE.format(
        rows=csv["rows"], unit="rows", seconds=csv["engine_seconds"]
    )
    assert STATUS["export_completed"]["outcome"]["export"]["format"] == "csv"
    assert len(STATUS["preview_completed"]["outcome"]["preview"]["names"]) <= models.PREVIEW_NAMES


def test_result_example_matches_the_model_wire_forms():
    result = STATUS["result"]["result"]
    summary_keys = set(
        models.Manifest(
            result["id"], "n", models.Role.QUERY, models.Molecule.PROTEIN, "t", 0, 0, (),
            models.NameTemplate.default(models.Molecule.PROTEIN),
        ).summary()
    )
    assert set(result["query"]) == summary_keys == set(result["subject"])
    details = engine.RunDetails(
        models.Program.BLASTP, "blastp", "v", ["x"], "/w", [],
        models.Manifest.from_json(_item_format(result["query"])),
        models.Manifest.from_json(_item_format(result["subject"])),
        "2026-11-25T18:04:05.123Z", 0.0, 0.0, 0.0, 0.0, 0.0,
    )
    assert set(result["details"]) == set(details.to_json())
    assert details.to_json()["program"] == "blastp"
    assert details.to_json()["query"] == result["query"]
    program = models.Program(result["program"])
    assert (result["query_unit"], result["subject_unit"]) == (
        program.query.unit, program.subject.unit,
    )
    assert (result["query_step"], result["subject_step"]) == (
        program.query_step, program.subject_step,
    )
    assert result["has_alignments"] is models.OutputMode(result["mode"]).has_alignments


def _item_format(summary):
    """Item-format manifest JSON for a wire item summary."""
    data = {
        "schema": 1, "id": summary["id"], "name": summary["name"], "role": summary["role"],
        "molecule": summary["molecule"], "created": summary["created"],
        "sequenceCount": summary["sequence_count"], "totalLength": summary["total_length"],
        "sources": summary["sources"], "template": summary["template"],
    }
    if summary["database_version"] is not None:
        data["databaseVersion"] = summary["database_version"]
    return data


def test_request_examples_parse_with_the_model_parsers():
    for name in ("search", "search_csv"):
        request = models.SearchRequest.from_json(REQUESTS[name])
        request.validate()
        request.settings.arguments(request.program, models.SETTING_FLAGS)
    csv = models.SearchRequest.from_json(REQUESTS["search_csv"])
    assert csv.mode is models.OutputMode.CSV and csv.csv.semantics is models.RowSemantics.HSPS
    assert csv.query.save == models.SaveRequest("Contigs", None)
    assert isinstance(csv.subject.input, models.SavedInput)
    create = REQUESTS["library_create"]
    assert models.Role(create["role"]) and models.Molecule(create["molecule"])
    side = {key: create[key] for key in ("input", "template", "save")}
    parsed = models.InputRequest.from_json(side, models.NameTemplate.default(models.Molecule.PROTEIN))
    parsed.template.validate(models.Molecule(create["molecule"]))
    assert parsed.save.replacing and models.is_uuid(parsed.save.replacing)
    preview = REQUESTS["preview_names"]
    models.InputRequest.from_json(
        {"input": preview["input"], "template": preview["template"]},
        models.NameTemplate.default(models.Molecule(preview["molecule"])),
    )
    for name in ("export_csv", "export_xml"):
        body = REQUESTS[name]
        format = models.ExportFormat(body["format"])
        scope = models.ResultScope.from_json(body["scope"])
        assert not (format.whole_run and scope.restricted)
        if format.delimited:
            models.DelimitedOptions.from_json(body["options"], format.delimiter)
    assert models.Preferences().updated(REQUESTS["preferences"]).threads == 4
    assert models.is_uuid(REQUESTS["cancel"]["operation_id"])
    assert models.is_uuid(REQUESTS["dismiss"]["result"])
    assert REQUESTS["toolchain_source"]["source"] in ("shared", "discover")
    assert REQUESTS["close_confirm"] == {"confirm": True}
    assert REQUESTS["close_decline"] == {"confirm": False}


def test_refusal_examples_are_the_error_bodies_the_models_produce():
    operation = RESPONSES["busy"]["body"]["busy"]
    expected = {
        "invalid": LocalError(RESPONSES["invalid"]["body"]["error"]),
        "invalid_with_details": LocalError(
            RESPONSES["invalid_with_details"]["body"]["error"],
            RESPONSES["invalid_with_details"]["body"]["details"],
        ),
        "not_found": models.NotFound(RESPONSES["not_found"]["body"]["error"]),
        "busy": models.Busy(operation["operation_id"], operation["kind"], operation["stage"]),
        "conflict": models.NameConflict(**_conflict("conflict")),
        "conflict_rename": models.NameConflict(
            **_conflict("conflict_rename"), message=RESPONSES["conflict_rename"]["body"]["error"]
        ),
        "pinned": models.ItemInUse(*RESPONSES["pinned"]["body"]["pinned"].values()),
        "holds_result_search": models.HoldsResult(
            RESPONSES["holds_result_search"]["body"]["holds_result"]["id"], True
        ),
        "holds_result_toolchain": models.HoldsResult(
            RESPONSES["holds_result_toolchain"]["body"]["holds_result"]["id"], False
        ),
        "expired": models.ResultExpired(RESPONSES["expired"]["body"]["expired"]["result"]),
    }
    for name, error in expected.items():
        assert RESPONSES[name] == {"status": error.status, "body": error.to_json()}, name
    assert [RESPONSES[n]["status"] for n in ("started", "forbidden", "too_large")] == [
        202, 403, 413,
    ]
    assert models.is_uuid(RESPONSES["started"]["body"]["operation_id"])
    assert RESPONSES["no_dialog"]["body"]["error"] == routes.NO_DIALOG
    assert RESPONSES["reveal_refused"]["body"]["error"] == session.REVEAL_REFUSED


def _conflict(name):
    conflict = RESPONSES[name]["body"]["conflict"]
    return {
        "role": conflict["role"], "item_id": conflict["id"], "name": conflict["name"],
        "in_use": conflict["in_use"],
    }


def test_page_examples_respect_limits_and_row_shapes():
    hsp_keys = set(results.Hsp(*range(19)).to_json())
    hits = RESPONSES["result_hits"]["body"]
    assert set(hits) == {"query", "rows", "total", "offset", "limit", "sort", "filter"}
    assert hits["limit"] == models.HIT_PAGE_SIZE and hits["sort"] in set(models.HitSort)
    for row in hits["rows"]:
        hit = results.Hit(
            row["id"], row["query_id"], row["subject_id"], "", row["subject_name"],
            row["max_bit_score"], row["min_evalue"], row["coverage"], row["total_bit_score"],
            row["hsp_count"], results.Hsp(**row["best"]),
        )
        assert hit.to_json() == row
        assert set(row["best"]) == hsp_keys  # no aligned strings in a hit page
    alignment = RESPONSES["result_alignment"]["body"]
    shown = alignment["hsp"]
    assert set(shown) == hsp_keys | {"query_sequence", "subject_sequence"}
    assert len(shown["query_sequence"]) == len(shown["subject_sequence"])
    assert len(shown["query_sequence"]) <= models.ALIGNMENT_COLUMNS
    assert 0 <= alignment["hsp_index"] < alignment["hsp_count"]
    assert (alignment["query_cursor"], alignment["subject_cursor"]) == (
        shown["query_start"], shown["subject_start"],
    )
    queries = RESPONSES["result_queries"]["body"]
    assert queries["limit"] == models.QUERY_PAGE_SIZE
    assert all(set(row) == {"id", "ordinal", "name", "length", "hit_count"}
               for row in queries["rows"])
    assert any(row["hit_count"] == 0 for row in queries["rows"])  # no-hit queries are listed
    sequences = RESPONSES["library_sequences"]["body"]
    assert sequences["limit"] == models.SEQUENCE_PAGE_SIZE
    assert all(set(row) == {"id", "ordinal", "name", "length"} for row in sequences["rows"])
    for name in ("library_sequence", "result_sequence"):
        body = RESPONSES[name]["body"]
        assert len(body["residues"]) <= models.PREVIEW_RESIDUES and body["unit"] in ("aa", "nt")
        assert models.Provenance.from_json(body["provenance"]).to_json() == body["provenance"]
    subject = RESPONSES["result_subject"]["body"]
    assert set(subject) == {"hit", "query", "subject", "query_molecule", "subject_molecule"}
    library = RESPONSES["library"]["body"]
    assert set(library) == {"revision", "items", "totals"}
    assert set(library["totals"]) == {"query", "database"}
    for item in library["items"]:
        role, molecule = models.Role(item["role"]), models.Molecule(item["molecule"])
        compatible = [
            p.value for p in models.Program
            if (p.query if role is models.Role.QUERY else p.subject) is molecule
        ]
        assert item["programs"] == compatible
    assert RESPONSES["preferences"]["body"] == models.Preferences().wire()
    files = RESPONSES["pick_files"]["body"]["files"]
    assert all(set(f) == {"path", "name", "bytes"} and os.path.isabs(f["path"]) for f in files)
    assert set(RESPONSES["pick_destination"]["body"]) == {"path", "name", "exists"}


def test_examples_hold_no_home_directory_and_no_long_residue_run():
    home = re.compile(r"(?i)/(?:users|home)/[a-z0-9._-]+")
    protein_run = re.compile(r"(?i)[ACDEFGHIKLMNPQRSTVWY]{30,}")
    nucleotide_run = re.compile(r"[ACGTUNacgtun]{60,}")
    for value in walk(EXAMPLES):
        if isinstance(value, str):
            assert not home.search(value), value
            assert not protein_run.search(value), value
            assert not nucleotide_run.search(value), value


def test_contract_text_names_every_stage_route_and_refusal():
    for stage in FIXED_STAGES:
        assert stage in CONTRACT, stage
    for name in ("busy", "conflict", "pinned", "holds_result", "expired"):
        assert f'"{name}"' in CONTRACT
    for kind in models.OperationKind:
        assert f"``{kind.value}``" in CONTRACT, kind
    paths = (
        "GET /api/local/status", "GET /api/local/definitions", "GET /api/local/preferences",
        "POST /api/local/preferences", "POST /api/local/toolchain/check",
        "POST /api/local/toolchain/folder", "POST /api/local/toolchain/source",
        "GET /api/local/library", "POST /api/local/library", "POST /api/local/library/refresh",
        "POST /api/local/library/<id>/rename", "POST /api/local/library/<id>/delete",
        "POST /api/local/library/<id>/rebuild", "GET /api/local/library/<id>/sequences",
        "POST /api/local/preview-names", "POST /api/local/search", "POST /api/local/cancel",
        "GET /api/local/result/queries", "GET /api/local/result/hits",
        "GET /api/local/result/alignment", "GET /api/local/result/subject",
        "GET /api/local/result/sequence", "POST /api/local/result/export",
        "POST /api/local/result/dismiss", "POST /api/local/pick-files",
        "POST /api/local/pick-folder", "POST /api/local/pick-destination",
        "POST /api/local/reveal", "POST /api/local/close",
    )
    for path in paths:
        assert path in CONTRACT, path
    for code in ("202", "400", "403", "404", "409", "410", "413"):
        assert code in CONTRACT
    assert routes.URL_PREFIX == "/api/local"
    assert routes.PASTE_ROUTES == ("search", "library", "preview-names")


def test_frozen_constants_of_the_stub_modules():
    assert toolchain.TOOLS == (
        "blastn", "blastp", "blastx", "tblastn", "tblastx", "makeblastdb", "blast_formatter",
        "blastdbcmd",
    )
    assert (toolchain.MINIMUM_VERSION, toolchain.QUALIFIED_VERSION) == ((2, 15, 0), "2.17.0+")
    assert process.FIXED_ENVIRONMENT == {
        "BLAST_USAGE_REPORT": "false", "NCBI_DONT_USE_NCBIRC": "1",
        "NCBI_DONT_USE_LOCAL_CONFIG": "1", "LC_ALL": "C",
    }
    assert process.INHERITED_ENVIRONMENT == ("PATH", "HOME", "TMPDIR", "LANG")
    assert process.SUPERVISOR_ENV == "KBLAST_SUPERVISOR"
    assert process.DEVELOPMENT_SUPERVISOR == Path("build.noindex/dev/kblast-supervisor")
    assert results.tabular_format(False) == (
        "6 qseqid sseqid qlen slen bitscore score evalue pident length gaps qstart qend "
        "sstart send qframe sframe nident positive"
    )
    assert results.tabular_format(True) == results.tabular_format(False) + " qseq sseq"
    assert results.INSERT_HSP.count("?") == len(results.TABULAR_FIELDS) + 2
    assert engine.DATABASE_TITLE == "Kblast managed database"
    assert (models.OWNER_MARKER, models.PARTIAL_PREFIX, models.PARTIAL_SUFFIX) == (
        "Kblast.local.workspace.v1", ".Kblast-", ".partial",
    )
    assert (models.RESULT_ARCHIVE_NAME, models.RESULT_INDEX_NAME, models.ENGINE_TABULAR_NAME) == (
        "result.asn", "results.sqlite", "engine.tsv",
    )


def test_reference_character_classes_differ_from_python_where_recorded():
    foundation, character = textrules.FOUNDATION_WHITESPACE, textrules.CHARACTER_WHITESPACE
    assert len(foundation) == 19 and len(textrules.FOUNDATION_WHITESPACE_AND_NEWLINES) == 26
    assert len(character) == 25 and len(textrules.NUMERIC_ADDITIONS) == 21
    assert "\u200b" in foundation and "\u200b" not in character
    assert "\n" not in foundation and "\n" in character
    assert textrules.FOUNDATION_WHITESPACE_AND_NEWLINES - foundation == models.NEWLINES
    # Python's str.isspace accepts four separators the reference does not.
    extra = {c for c in map(chr, range(0x110000)) if c.isspace()} - character
    assert extra == {"\x1c", "\x1d", "\x1e", "\x1f"}
    assert textrules.NEWLINES is models.NEWLINES


def test_created_managed_directories_are_owner_only_and_never_symbolic_links(tmp_path):
    target = tmp_path / "Application Support" / "a \"b\"" / "c"
    ensure_directory(target)
    ensure_directory(target)  # idempotent
    for directory in (target, target.parent, target.parent.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    ensure_directory(existing)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755  # an existing mode is kept
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(LocalError, match="Unsafe managed directory: link"):
        ensure_directory(link)
    regular = tmp_path / "file"
    regular.write_text("x")
    with pytest.raises(LocalError, match="Unsafe managed directory: file"):
        ensure_directory(regular)
    with pytest.raises(LocalError, match="Unsafe managed directory"):
        ensure_directory(regular / "below")
