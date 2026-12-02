import json
import re
import stat
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from kblast.local import models as m
from kblast.local.models import (
    Cancellation,
    Cancelled,
    DelimitedOptions,
    ExportField,
    ExportFormat,
    HitSort,
    InputRequest,
    LocalError,
    Manifest,
    Molecule,
    NameTemplate,
    OutputMode,
    Preferences,
    Program,
    Provenance,
    ResultScope,
    Role,
    RowSemantics,
    SearchRequest,
    SearchSettings,
)

ITEM = "0B6F2B0E-6D1C-4E5B-9E55-3C1B6D6A4F10"
ALL_FLAGS = frozenset(m.SETTING_FLAGS)
PROTEIN, NUCLEOTIDE = Molecule.PROTEIN, Molecule.NUCLEOTIDE


def manifest(**changes):
    values = dict(
        id=ITEM, name="Café", role=Role.DATABASE, molecule=PROTEIN,
        created="2026-11-25T18:04:05.123Z", sequence_count=2, total_length=10,
        sources=("a.fa", "b.gbk"), template=NameTemplate.default(PROTEIN),
    )
    values.update(changes)
    return Manifest(**values)


# --------------------------------------------------------------- programs and molecules


def test_program_molecule_table_matches_the_five_blast_programs():
    table = {
        p.value: (p.query.value, p.subject.value, p.default_task, p.has_gaps, p.has_strand)
        for p in Program
    }
    assert table == {
        "blastn": ("nucleotide", "nucleotide", "megablast", True, True),
        "blastp": ("protein", "protein", "blastp", True, False),
        "blastx": ("nucleotide", "protein", "blastx", True, True),
        "tblastn": ("protein", "nucleotide", "tblastn", True, False),
        "tblastx": ("nucleotide", "nucleotide", "tblastx", False, True),
    }
    assert list(table) == ["blastn", "blastp", "blastx", "tblastn", "tblastx"]


def test_translated_sides_step_three_coordinates_per_residue():
    steps = {p.value: (p.query_step, p.subject_step) for p in Program}
    assert steps == {
        "blastn": (1, 1), "blastp": (1, 1), "blastx": (3, 1), "tblastn": (1, 3),
        "tblastx": (3, 3),
    }


def test_molecule_role_and_mode_properties():
    assert (PROTEIN.db_type, NUCLEOTIDE.db_type) == ("prot", "nucl")
    assert (PROTEIN.unit, NUCLEOTIDE.unit) == ("aa", "nt")
    assert PROTEIN.label == "Protein · GenBank CDS proteins"
    assert NUCLEOTIDE.label == "Nucleotide · whole GenBank records"
    assert (Role.QUERY.folder, Role.DATABASE.folder) == ("Saved Queries", "Saved Databases")
    assert [(o.value, o.label, o.has_alignments) for o in OutputMode] == [
        ("table", "Table only", False),
        ("alignments", "Table + alignments", True),
        ("overview", "Table + alignments + overview", True),
        ("csv", "CSV-only", False),
    ]
    assert m.DEFAULT_MODE is OutputMode.ALIGNMENTS


# ------------------------------------------------------------------ names and constants


def test_on_disk_names_page_sizes_and_identifier_prefix():
    assert (m.SAVED_QUERIES, m.SAVED_DATABASES, m.STAGING, m.JOBS) == (
        "Saved Queries", "Saved Databases", "Staging", "Jobs",
    )
    assert (m.MANIFEST_NAME, m.FASTA_NAME, m.INDEX_NAME, m.DATABASE_NAME) == (
        "manifest.json", "sequences.fa", "sequences.sqlite", "db",
    )
    assert (m.HIT_PAGE_SIZE, m.QUERY_PAGE_SIZE, m.ALIGNMENT_COLUMNS) == (50, 200, 600)
    assert (m.SEQUENCE_PAGE_SIZE, m.PREVIEW_RESIDUES, m.PREVIEW_NAMES) == (100, 10_000, 3)
    assert m.PASTE_REQUEST_BYTES == 64 * 1024 * 1024
    assert m.SEQUENCE_ID_PREFIX == "kb"
    assert [m.sequence_id(n) for n in (1, 2, 46987)] == ["kb1", "kb2", "kb46987"]
    assert m.strip_local_prefix("lcl|kb7") == "kb7"
    assert m.strip_local_prefix("kb7") == "kb7"
    assert m.strip_local_prefix("lcl|lcl|kb7") == "lcl|kb7"
    assert [m.is_sequence_id(t) for t in ("kb1", "kb10", "kb0", "kb01", "KB1", "kb", "kb1 ", 1)] == [
        True, True, False, False, False, False, False, False,
    ]


def test_stage_strings_are_exact():
    assert {
        m.STAGE_PREPARING_SEARCH, m.STAGE_IMPORTING_QUERIES, m.STAGE_IMPORTING_SUBJECTS,
        m.STAGE_BUILDING_DATABASE, m.STAGE_SAVING_QUERIES, m.STAGE_SAVING_DATABASE,
        m.STAGE_REBUILDING_DATABASE, m.STAGE_WRITING_CSV, m.STAGE_FORMATTING_INDEX,
        m.STAGE_INDEXING_HITS, m.STAGE_DISMISSING_RESULT, m.STAGE_CHECKING_TOOLS,
        m.STAGE_READING_PREVIEW, m.STAGE_CREATING_ITEM, m.STAGE_DELETING_ITEM,
        m.STAGE_RENAMING_ITEM, m.STAGE_REFRESHING_LIBRARY, m.STAGE_CANCELLING,
    } == {
        "Preparing search", "Importing queries", "Importing subjects",
        "Building subject database", "Saving queries", "Saving database",
        "Rebuilding database", "Writing CSV", "Formatting result index", "Indexing hits",
        "Dismissing result", "Checking BLAST+ executables", "Reading name preview",
        "Creating Library item", "Deleting saved item", "Renaming saved item",
        "Refreshing Library", "Cancelling · waiting for owned processes to stop",
    }
    assert [m.stage_running(p) for p in Program] == [
        "Running blastn", "Running blastp", "Running blastx", "Running tblastn",
        "Running tblastx",
    ]
    assert [m.stage_exporting(f) for f in ExportFormat] == [
        "Exporting CSV", "Exporting TSV", "Exporting HTML", "Exporting XML", "Exporting TEXT",
        "Exporting FASTA", "Exporting SVG",
    ]
    assert (m.stage_importing(Role.QUERY), m.stage_importing(Role.DATABASE)) == (
        "Importing queries", "Importing subjects",
    )
    assert (m.stage_saving(Role.QUERY), m.stage_saving(Role.DATABASE)) == (
        "Saving queries", "Saving database",
    )
    # Every operation kind except export has a fixed first stage.
    assert set(m.INITIAL_STAGES) == set(m.OperationKind) - {m.OperationKind.EXPORT}
    assert m.saved_notice(manifest(name="Example proteins")) == "Saved Example proteins"


def test_identifiers_and_timestamps_have_one_canonical_form():
    first, second = m.new_uuid(), m.new_uuid()
    assert first != second and m.is_uuid(first) and m.is_uuid(second)
    assert not m.is_uuid(first.lower())
    assert not m.is_uuid("{" + first + "}")
    assert not m.is_uuid(first + "\n")
    assert not m.is_uuid(None)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", m.utc_now())


# ------------------------------------------------------------------------- templates


def test_default_templates_and_allowed_fields():
    assert NameTemplate.default(PROTEIN) == NameTemplate(("gene", "product", "locus_tag"), " | ")
    assert NameTemplate.default(NUCLEOTIDE) == NameTemplate(("record name", "description"))
    assert NameTemplate.allowed(PROTEIN) == (
        "gene", "product", "locus_tag", "protein_id", "record identifier", "CDS coordinates",
    )
    assert NameTemplate.allowed(NUCLEOTIDE) == ("record name", "accession", "description")


def test_template_resolution_omits_missing_fields_and_falls_back():
    template = NameTemplate(("gene", "product", "locus_tag"))
    values = {"gene": "abc", "product": "", "locus_tag": "T_1", "protein_id": "P1"}
    assert template.resolve(values, "fallback") == "abc | T_1"
    assert template.resolve({"product": ""}, "REC:CDS1:1..9") == "REC:CDS1:1..9"
    assert NameTemplate((), " | ").resolve(values, "fallback") == "fallback"
    assert NameTemplate(("locus_tag", "gene"), "/").resolve(values, "x") == "T_1/abc"


@pytest.mark.parametrize(
    ("template", "molecule"),
    [
        (NameTemplate(("gene", "accession")), PROTEIN),  # nucleotide-only field
        (NameTemplate(("gene",)), NUCLEOTIDE),  # protein-only field
        (NameTemplate(("gene", "gene")), PROTEIN),  # repeated
        (NameTemplate(("gene",), "a\nb"), PROTEIN),
        (NameTemplate(("gene",), "a\rb"), PROTEIN),
        (NameTemplate(("gene",), "a\x0bb"), PROTEIN),
        (NameTemplate(("gene",), "a\x0cb"), PROTEIN),
        (NameTemplate(("gene",), "a\x85b"), PROTEIN),
        (NameTemplate(("gene",), "a\u2028b"), PROTEIN),
        (NameTemplate(("gene",), "a\u2029b"), PROTEIN),
        (NameTemplate(("gene",), "a\0b"), PROTEIN),
    ],
)
def test_template_validation_rejects(template, molecule):
    with pytest.raises(LocalError, match="distinct supported naming fields"):
        template.validate(molecule)


def test_template_validation_accepts_empty_fields_and_odd_single_line_delimiters():
    NameTemplate((), "").validate(PROTEIN)
    NameTemplate(("CDS coordinates", "record identifier"), "\t→ ").validate(PROTEIN)
    NameTemplate(("accession", "record name", "description"), ", ").validate(NUCLEOTIDE)


def test_template_json_round_trip_and_strict_parsing():
    template = NameTemplate(("product", "gene"), " / ")
    assert template.to_json() == {"fields": ["product", "gene"], "delimiter": " / "}
    assert NameTemplate.from_json(template.to_json()) == template
    assert NameTemplate.from_json({"fields": ["gene"]}).delimiter == " | "
    for bad in (None, [], {"fields": "gene"}, {"fields": [1]}, {"fields": [], "delimiter": 3},
                {"fields": [], "extra": 1}, {}):
        with pytest.raises(LocalError):
            NameTemplate.from_json(bad)


# ------------------------------------------------------------------- number grammar

# Accepted and refused texts recorded from the reference runtime's Double(String).
ACCEPTED_NUMBERS = {
    "10": 10.0, "1e-8": 1e-8, "1E5": 1e5, "5.": 5.0, ".5": 0.5, "+5": 5.0, "-0": 0.0,
    "0x10": 16.0, "0x1p3": 8.0, "0x1P3": 8.0, "0x.8": 0.5, "0x1.": 1.0, "0xAB": 171.0,
    "0x1e5": 485.0, "+0x10": 16.0, "-0x1p-3": -0.125, "00012": 12.0, "1e0005": 1e5,
    "-.5e-3": -0.0005, "5.e3": 5000.0, "1e-400": 0.0, "1E+05": 1e5, "1e308": 1e308,
}
REFUSED_NUMBERS = [
    "", " 5", "5 ", "\t1", "1\n", "1_0", "1,5", "e5", "1e", "1e+", ".", "+", "-", "--1", "+-1",
    "1.2.3", "1e5.", ".e5", "5e", "1d5", "1f", "1L", "0x", "0X10", "0X1P-2", "0xg", "0xp1",
    "0x1p", "0x1p3.0", "0b11", "0o7", "50%", "١٠", "１２", "1٠", "1 e5", "+ 1",
    # Valid for the reference but not finite, so never usable as a setting.
    "inf", "-inf", "Infinity", "INF", "nan", "NaN", "nan(0x1)", "snan", "1e400", "1.8e308",
    # The reference stops at an embedded NUL; this port refuses it.
    "5\0",
]


@pytest.mark.parametrize(("text", "value"), sorted(ACCEPTED_NUMBERS.items()))
def test_finite_number_accepts_the_reference_grammar(text, value):
    assert m.finite_number(text) == value


@pytest.mark.parametrize("text", REFUSED_NUMBERS)
def test_finite_number_refuses(text):
    assert m.finite_number(text) is None


def test_finite_number_refuses_non_text():
    assert [m.finite_number(v) for v in (10, 1.5, None, b"1", True)] == [None] * 5


def test_single_line_rule_matches_the_reference_newline_set():
    assert m.NEWLINES == set("\n\x0b\x0c\r\x85\u2028\u2029")
    assert m.is_single_line("a b\tc\x1c\u200b\xa0")
    assert not any(m.is_single_line(f"a{c}b") for c in [*m.NEWLINES, "\0"])


# ------------------------------------------------------------ provenance and manifest


def test_provenance_item_format_uses_camel_case_and_omits_nulls():
    minimal = Provenance("a.fa")
    assert minimal.to_json() == {
        "source": "a.fa", "record": "", "qualifiers": {}, "recordFields": {},
        "suppliedTranslation": False,
    }
    full = Provenance(
        "c.gbk", "REC", "header text", "complement(1..9)", {"gene": ["a", "b"]},
        {"record name": "REC"}, True, ["note"],
    )
    assert full.to_json() == {
        "source": "c.gbk", "record": "REC", "originalHeader": "header text",
        "location": "complement(1..9)", "qualifiers": {"gene": ["a", "b"]},
        "recordFields": {"record name": "REC"}, "suppliedTranslation": True,
        "processingNotes": ["note"],
    }
    assert Provenance.decode(full.encode()) == full
    assert Provenance.decode(minimal.encode()) == minimal
    # An empty note list is kept distinct from no notes.
    assert Provenance.decode(Provenance("x", processing_notes=[]).encode()).processing_notes == []


def test_provenance_text_is_compact_sorted_and_keeps_unicode():
    text = Provenance("é/ü.fa", record="r", location="1..9").encode()
    assert text == (
        '{"location":"1..9","qualifiers":{},"record":"r","recordFields":{},'
        '"source":"é/ü.fa","suppliedTranslation":false}'
    )


def test_provenance_reads_text_written_by_the_reference_encoder():
    # The reference escapes "/" and writes keys in any order.
    text = (
        '{"suppliedTranslation":true,"source":"dir\\/c.gbk","record":"REC",'
        '"qualifiers":{"product":["a\\/b"]},"recordFields":{},"location":"1..9"}'
    )
    assert Provenance.decode(text) == Provenance(
        "dir/c.gbk", "REC", None, "1..9", {"product": ["a/b"]}, {}, True, None
    )
    for bad in ("not json", "[]", '{"record": "r"}', '{"source": "s", "qualifiers": 3}'):
        with pytest.raises(LocalError, match="provenance is unreadable"):
            Provenance.decode(bad)


def test_manifest_item_format_keys_and_round_trip():
    data = manifest().to_json()
    assert data == {
        "schema": 1, "id": ITEM, "name": "Café", "role": "database", "molecule": "protein",
        "created": "2026-11-25T18:04:05.123Z", "sequenceCount": 2, "totalLength": 10,
        "sources": ["a.fa", "b.gbk"],
        "template": {"fields": ["gene", "product", "locus_tag"], "delimiter": " | "},
    }
    built = manifest(database_version="makeblastdb: 2.17.0+")
    assert built.to_json()["databaseVersion"] == "makeblastdb: 2.17.0+"
    for item in (manifest(), built):
        assert Manifest.from_json(json.loads(json.dumps(item.to_json()))) == item
        assert Manifest.decode(item.encode()) == item
    assert "Café" in manifest().encode()  # written as UTF-8, not escaped


def test_manifest_summary_is_the_snake_case_wire_form():
    assert manifest().summary() == {
        "id": ITEM, "name": "Café", "role": "database", "molecule": "protein",
        "created": "2026-11-25T18:04:05.123Z", "sequence_count": 2, "total_length": 10,
        "sources": ["a.fa", "b.gbk"],
        "template": {"fields": ["gene", "product", "locus_tag"], "delimiter": " | "},
        "database_version": None,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"schema": 2},
        {"schema": "1"},
        {"id": ITEM.lower()},
        {"id": "not-a-uuid"},
        {"name": 5},
        {"role": "subject"},
        {"molecule": "dna"},
        {"created": 815706180.43},  # a reference-date number is not accepted
        {"created": "2026-11-25T18:04:05"},  # no zone
        {"created": "2026-11-25T19:04:05+01:00"},  # not UTC
        {"created": "yesterday"},
        {"sequenceCount": -1},
        {"sequenceCount": 2.0},
        {"totalLength": True},
        {"sources": "a.fa"},
        {"sources": [1]},
        {"template": {"fields": "gene"}},
        {"databaseVersion": 2},
    ],
)
def test_manifest_refuses_inconsistent_metadata(change):
    data = {**manifest().to_json(), **change}
    with pytest.raises(LocalError, match="Saved item metadata is unreadable"):
        Manifest.from_json(data)


def test_manifest_refuses_missing_keys_and_non_objects():
    for key in manifest().to_json():
        data = manifest().to_json()
        del data[key]
        with pytest.raises(LocalError):
            Manifest.from_json(data)
    for bad in (None, [], "text"):
        with pytest.raises(LocalError):
            Manifest.from_json(bad)
    with pytest.raises(LocalError):
        Manifest.decode("{not json")


def test_manifest_accepts_an_explicit_zero_offset():
    data = {**manifest().to_json(), "created": "2026-11-25T18:04:05.123456+00:00"}
    assert Manifest.from_json(data).created == "2026-11-25T18:04:05.123456+00:00"


def test_manifest_file_is_replaced_atomically_and_owner_only(tmp_path):
    manifest().write(tmp_path)
    path = tmp_path / "manifest.json"
    assert Manifest.read(tmp_path) == manifest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    renamed = manifest(name="Renamed")
    renamed.write(tmp_path)
    assert Manifest.read(tmp_path) == renamed
    assert [p.name for p in tmp_path.iterdir()] == ["manifest.json"]  # no temporary left
    assert path.read_text(encoding="utf-8").endswith("\n")
    with pytest.raises(LocalError, match="unreadable"):
        Manifest.read(tmp_path / "missing")


def test_dataset_paths_and_manifest_replacement(tmp_path):
    data = m.Dataset(tmp_path, manifest())
    assert data.fasta == tmp_path / "sequences.fa"
    assert data.index == tmp_path / "sequences.sqlite"
    assert data.database == tmp_path / "db"
    assert data.manifest_path == tmp_path / "manifest.json"
    assert data.annotations == tmp_path / "annotations"
    updated = data.with_manifest(manifest(name="other"))
    assert (updated.directory, updated.manifest.name, data.manifest.name) == (
        tmp_path, "other", "Café",
    )


def test_sequence_info_wire_row_carries_provenance_only_when_loaded():
    info = m.SequenceInfo("kb3", 3, "name", 12, 40)
    assert info.to_json() == {"id": "kb3", "ordinal": 3, "name": "name", "length": 12}
    loaded = m.SequenceInfo("kb3", 3, "name", 12, 40, Provenance("a.fa"))
    assert loaded.to_json()["provenance"] == Provenance("a.fa").to_json()


# ---------------------------------------------------------------------------- inputs


def test_inputs_parse_from_the_wire():
    files = m.input_from_json({"kind": "files", "paths": ["/data/a.fa", "/data/b c.gbk"]})
    assert files == m.FilesInput((Path("/data/a.fa"), Path("/data/b c.gbk")))
    assert m.input_from_json({"kind": "paste", "text": ""}) == m.PasteInput("")
    assert m.input_from_json({"kind": "saved", "id": ITEM}) == m.SavedInput(ITEM)


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"kind": "url", "href": "x"},
        {"kind": "files"},
        {"kind": "files", "paths": []},
        {"kind": "files", "paths": "/data/a.fa"},
        {"kind": "files", "paths": ["relative/a.fa"]},
        {"kind": "files", "paths": ["~/a.fa"]},
        {"kind": "files", "paths": ["/data/a\0.fa"]},
        {"kind": "files", "paths": [7]},
        {"kind": "files", "paths": ["/data/a.fa"], "text": "x"},
        {"kind": "paste"},
        {"kind": "paste", "text": 5},
        {"kind": "saved", "id": ITEM.lower()},
        {"kind": "saved", "id": "kb1"},
    ],
)
def test_malformed_inputs_are_refused(data):
    with pytest.raises(LocalError):
        m.input_from_json(data)


def test_input_request_defaults_template_and_ignores_save_for_saved_items():
    default = NameTemplate.default(NUCLEOTIDE)
    plain = InputRequest.from_json({"input": {"kind": "paste", "text": "ACGT"}}, default)
    assert plain == InputRequest(m.PasteInput("ACGT"), None, default)
    saved = InputRequest.from_json(
        {"input": {"kind": "saved", "id": ITEM}, "save": {"name": "again"}}, default
    )
    assert saved.save is None
    chosen = InputRequest.from_json(
        {
            "input": {"kind": "paste", "text": "ACGT"},
            "template": {"fields": ["accession"], "delimiter": "-"},
            "save": {"name": "  Mine ", "replacing": ITEM},
        },
        default,
    )
    assert chosen.template == NameTemplate(("accession",), "-")
    assert chosen.save == m.SaveRequest("  Mine ", ITEM)  # trimming is the Library's rule
    assert InputRequest.from_json({"input": {"kind": "paste", "text": "A"}, "save": None},
                                  default).save is None
    for bad in ({"input": {"kind": "paste", "text": "A"}, "save": {"name": 1}},
                {"input": {"kind": "paste", "text": "A"}, "save": {"name": "x", "replacing": "y"}},
                {"input": {"kind": "paste", "text": "A"}, "name": "x"}):
        with pytest.raises(LocalError):
            InputRequest.from_json(bad, default)


# -------------------------------------------------------------------------- settings

FILLED = SearchSettings(
    evalue="1e-8", max_targets=250, threads=4, word_size="3", matrix="BLOSUM62", reward="2",
    penalty="-3", gap_open="11", gap_extend="1", filtering="yes", soft_masking="false",
    coverage="50", identity="90", strand="minus",
)
BASE = ["-evalue", "1e-8", "-max_target_seqs", "250", "-num_threads", "4", "-word_size", "3"]
PROTEIN_TAIL = ["-seg", "yes", "-soft_masking", "false", "-qcov_hsp_perc", "50"]
GAPS = ["-gapopen", "11", "-gapextend", "1"]
EXPECTED_ARGUMENTS = {
    Program.BLASTN: [
        *BASE, "-reward", "2", "-penalty", "-3", "-perc_identity", "90", *GAPS, "-dust", "yes",
        "-soft_masking", "false", "-qcov_hsp_perc", "50", "-strand", "minus",
    ],
    Program.BLASTP: [*BASE, "-matrix", "BLOSUM62", *GAPS, *PROTEIN_TAIL],
    Program.BLASTX: [*BASE, "-matrix", "BLOSUM62", *GAPS, *PROTEIN_TAIL, "-strand", "minus"],
    Program.TBLASTN: [*BASE, "-matrix", "BLOSUM62", *GAPS, *PROTEIN_TAIL],
    Program.TBLASTX: [*BASE, "-matrix", "BLOSUM62", *PROTEIN_TAIL, "-strand", "minus"],
}


def test_setting_defaults():
    assert SearchSettings().to_json() == {
        "evalue": "10", "max_targets": 500, "threads": 1, "word_size": "", "matrix": "",
        "reward": "", "penalty": "", "gap_open": "", "gap_extend": "", "filtering": "default",
        "soft_masking": "default", "coverage": "", "identity": "", "strand": "both",
    }


@pytest.mark.parametrize("program", list(Program))
def test_filled_settings_give_the_program_specific_arguments(program):
    assert FILLED.arguments(program, ALL_FLAGS) == EXPECTED_ARGUMENTS[program]


@pytest.mark.parametrize("program", list(Program))
def test_default_settings_pass_only_the_always_present_arguments(program):
    expected = ["-evalue", "10", "-max_target_seqs", "500", "-num_threads", "1"]
    if program.has_strand:
        expected += ["-strand", "both"]  # the reference always states the query strand
    assert SearchSettings().arguments(program, ALL_FLAGS) == expected


@pytest.mark.parametrize("program", list(Program))
def test_blank_options_pass_nothing_even_when_no_flag_is_supported(program):
    supported = {"strand"} if program.has_strand else set()
    arguments = SearchSettings().arguments(program, supported)
    assert arguments[:4] == ["-evalue", "10", "-max_target_seqs", "500"]
    assert arguments[4:] == (["-strand", "both"] if program.has_strand else [])


@pytest.mark.parametrize(
    ("program", "change", "flag"),
    [
        (Program.BLASTP, {"word_size": "3"}, "word_size"),
        (Program.BLASTP, {"matrix": "PAM30"}, "matrix"),
        (Program.BLASTN, {"reward": "1"}, "reward"),
        (Program.BLASTN, {"penalty": "-2"}, "penalty"),
        (Program.BLASTN, {"identity": "95"}, "perc_identity"),
        (Program.BLASTX, {"gap_open": "11"}, "gapopen"),
        (Program.TBLASTN, {"gap_extend": "1"}, "gapextend"),
        (Program.BLASTN, {"filtering": "no"}, "dust"),
        (Program.TBLASTX, {"filtering": "yes"}, "seg"),
        (Program.BLASTP, {"soft_masking": "true"}, "soft_masking"),
        (Program.TBLASTN, {"coverage": "80"}, "qcov_hsp_perc"),
        (Program.BLASTX, {}, "strand"),  # stated for every nucleotide query
    ],
)
def test_a_filled_option_without_installed_support_is_an_error_not_a_silent_drop(
    program, change, flag
):
    settings = replace(SearchSettings(), **change)
    with pytest.raises(LocalError) as error:
        settings.arguments(program, ALL_FLAGS - {flag})
    assert error.value.message == (
        f"The installed {program.value} does not support -{flag}. Reset this setting."
    )
    assert f"-{flag}" in settings.arguments(program, ALL_FLAGS)


def test_thread_count_without_support_passes_nothing_at_one_and_fails_above():
    without = ALL_FLAGS - {"num_threads"}
    assert SearchSettings().arguments(Program.BLASTP, without) == [
        "-evalue", "10", "-max_target_seqs", "500",
    ]
    with pytest.raises(LocalError, match="no thread-count option"):
        SearchSettings(threads=2).arguments(Program.BLASTP, without)


def test_options_that_do_not_apply_to_a_program_are_ignored():
    nucleotide_only = SearchSettings(reward="x", penalty="y", identity="900")
    assert nucleotide_only.arguments(Program.BLASTP, ALL_FLAGS) == [
        "-evalue", "10", "-max_target_seqs", "500", "-num_threads", "1",
    ]
    protein_only = SearchSettings(matrix="NOT_A_MATRIX")
    assert "-matrix" not in protein_only.arguments(Program.BLASTN, ALL_FLAGS)
    ungapped = SearchSettings(gap_open="x", gap_extend="y")
    assert "-gapopen" not in ungapped.arguments(Program.TBLASTX, ALL_FLAGS)
    stranded = SearchSettings(strand="sideways")
    assert "-strand" not in stranded.arguments(Program.TBLASTN, ALL_FLAGS)


@pytest.mark.parametrize(
    ("program", "change", "message"),
    [
        (Program.BLASTP, {"evalue": ""}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": "-1"}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": "inf"}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": "nan"}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": " 10"}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": "1e400"}, "nonnegative finite E-value"),
        (Program.BLASTP, {"evalue": 10}, "nonnegative finite E-value"),
        (Program.BLASTP, {"max_targets": 0}, "positive target/thread counts"),
        (Program.BLASTP, {"max_targets": "500"}, "positive target/thread counts"),
        (Program.BLASTP, {"max_targets": True}, "positive target/thread counts"),
        (Program.BLASTP, {"threads": 0}, "positive target/thread counts"),
        (Program.BLASTP, {"threads": 1.0}, "positive target/thread counts"),
        (Program.BLASTP, {"word_size": "three"}, "Invalid value for word_size."),
        (Program.BLASTP, {"word_size": " 3"}, "Invalid value for word_size."),
        (Program.BLASTP, {"gap_open": "1_1"}, "Invalid value for gapopen."),
        (Program.BLASTP, {"coverage": "100.5"}, "Invalid value for qcov_hsp_perc."),
        (Program.BLASTP, {"coverage": "-1"}, "Invalid value for qcov_hsp_perc."),
        (Program.BLASTN, {"identity": "101"}, "Invalid value for perc_identity."),
        (Program.BLASTN, {"reward": "inf"}, "Invalid value for reward."),
        (Program.BLASTP, {"matrix": "BLOSUM61"}, "Choose a supported protein matrix."),
        (Program.BLASTP, {"filtering": "on"}, "Invalid filtering choice."),
        (Program.BLASTP, {"soft_masking": "yes"}, "Invalid masking choice."),
        (Program.BLASTN, {"strand": "sideways"}, "Invalid query strand."),
        (Program.BLASTN, {"strand": ""}, "Invalid query strand."),
    ],
)
def test_invalid_settings_are_refused_before_any_command_is_built(program, change, message):
    with pytest.raises(LocalError, match=re.escape(message)):
        replace(SearchSettings(), **change).arguments(program, ALL_FLAGS)


def test_setting_text_reaches_blast_exactly_as_typed():
    settings = SearchSettings(evalue="1E-08", word_size="+3", coverage="100.", gap_open="0x10")
    arguments = settings.arguments(Program.BLASTP, ALL_FLAGS)
    assert arguments[1] == "1E-08"
    assert arguments[arguments.index("-word_size") + 1] == "+3"
    assert arguments[arguments.index("-qcov_hsp_perc") + 1] == "100."
    assert arguments[arguments.index("-gapopen") + 1] == "0x10"
    assert SearchSettings(evalue="0").arguments(Program.BLASTP, ALL_FLAGS)[1] == "0"
    assert SearchSettings(coverage="0").arguments(Program.BLASTP, ALL_FLAGS)[-2:] == [
        "-qcov_hsp_perc", "0",
    ]


def test_every_matrix_is_accepted_for_protein_scoring():
    for matrix in m.MATRICES:
        arguments = SearchSettings(matrix=matrix).arguments(Program.TBLASTN, ALL_FLAGS)
        assert arguments[arguments.index("-matrix") + 1] == matrix
    assert m.MATRICES == (
        "BLOSUM45", "BLOSUM50", "BLOSUM62", "BLOSUM80", "BLOSUM90", "PAM30", "PAM70", "PAM250",
    )


def test_setting_rules_agree_with_the_argument_builder():
    """The table the page uses to decide which controls to show must describe exactly the
    flags ``arguments`` can emit for each program."""
    assert [rule.name for rule in m.SETTING_RULES] == [
        "threads", "word_size", "matrix", "reward", "penalty", "identity", "gap_open",
        "gap_extend", "filtering", "soft_masking", "coverage", "strand",
    ]
    assert {rule.name for rule in m.SETTING_RULES} | {"evalue", "max_targets"} == set(
        SearchSettings.__dataclass_fields__
    )
    for program in Program:
        emitted = {a[1:] for a in FILLED.arguments(program, ALL_FLAGS)[4:] if a.startswith("-")}
        emitted.discard("3")  # the negative penalty value "-3"
        declared = {rule.flag(program) for rule in m.SETTING_RULES} - {None}
        assert emitted == declared
        assert declared <= ALL_FLAGS
    used = {rule.flag(p) for rule in m.SETTING_RULES for p in Program} - {None}
    assert used == ALL_FLAGS


def test_settings_parse_strictly_from_the_wire():
    defaults = SearchSettings(threads=6)
    assert SearchSettings.from_json({}, defaults) == defaults
    parsed = SearchSettings.from_json({"evalue": "1e-5", "max_targets": 20}, defaults)
    assert (parsed.evalue, parsed.max_targets, parsed.threads) == ("1e-5", 20, 6)
    assert SearchSettings.from_json(FILLED.to_json()) == FILLED
    for bad in (None, [], {"evalue": 10}, {"max_targets": "500"}, {"threads": 1.0},
                {"threads": True}, {"word_size": 3}, {"task": "blastp-short"},
                {"evalue": "1\0"}, {"strand": None}):
        with pytest.raises(LocalError):
            SearchSettings.from_json(bad)


# --------------------------------------------------------------------- export fields


def test_export_fields_have_unique_ids_labels_and_a_level():
    fields = list(ExportField)
    assert len(fields) == 30
    assert len({f.value for f in fields}) == 30
    assert len({f.label for f in fields}) == 30
    assert all(f.label and f.level in ("both", "hits", "hsps") for f in fields)
    by_level = {level: [f.value for f in fields if f.level == level] for level in
                ("both", "hits", "hsps")}
    assert by_level["both"] == [
        "query_name", "query_id", "query_length", "subject_name", "subject_id", "subject_length",
    ]
    assert by_level["hits"] == [
        "max_hsp_bit_score", "min_hsp_evalue", "reported_hsp_query_coverage_percent",
        "total_hsp_bit_score", "hsp_count", "best_hsp_identity_percent",
        "best_hsp_alignment_length", "best_hsp_gaps",
    ]
    assert by_level["hsps"] == [
        "hsp_bit_score", "hsp_raw_score", "hsp_evalue", "hsp_identity_percent",
        "hsp_alignment_length", "hsp_gaps", "hsp_query_start", "hsp_query_end",
        "hsp_subject_start", "hsp_subject_end", "hsp_query_frame", "hsp_subject_frame",
        "hsp_identical_residues", "hsp_positive_residues", "hsp_aligned_query",
        "hsp_aligned_subject",
    ]
    # Hit-level identity, length and gaps say in their name that they describe one HSP.
    assert all(f.value.startswith("best_hsp_") for f in
               (ExportField.BEST_IDENTITY, ExportField.BEST_LENGTH, ExportField.BEST_GAPS))


def test_export_defaults_per_row_level():
    assert [f.value for f in DelimitedOptions.defaults(RowSemantics.HITS)] == [
        "query_name", "query_id", "subject_name", "subject_id", "max_hsp_bit_score", "min_hsp_evalue",
        "reported_hsp_query_coverage_percent", "best_hsp_identity_percent",
        "best_hsp_alignment_length", "best_hsp_gaps", "hsp_count",
    ]
    assert [f.value for f in DelimitedOptions.defaults(RowSemantics.HSPS)] == [
        "query_name", "query_id", "subject_name", "subject_id", "hsp_bit_score", "hsp_evalue",
        "hsp_identity_percent",
        "hsp_alignment_length", "hsp_gaps", "hsp_query_start", "hsp_query_end",
        "hsp_subject_start", "hsp_subject_end", "hsp_query_frame", "hsp_subject_frame",
    ]
    for semantics in RowSemantics:
        options = DelimitedOptions(semantics)
        options.validate()
        assert options.fields == DelimitedOptions.defaults(semantics)
        assert not options.needs_sequences
        available = DelimitedOptions.available(semantics)
        assert set(options.fields) <= set(available)
        assert len(available) == (14 if semantics is RowSemantics.HITS else 22)
    assert RowSemantics.HITS.label == "One row per subject hit"
    assert RowSemantics.HSPS.label == "HSP detail · one row per alignment"


def test_delimited_options_validation_and_sequence_need():
    hits, hsps = RowSemantics.HITS, RowSemantics.HSPS
    for bad in (
        DelimitedOptions(hits, (ExportField.QUERY_START,)),  # HSP field in hit rows
        DelimitedOptions(hsps, (ExportField.COVERAGE,)),  # hit field in HSP rows
        DelimitedOptions(hits, (ExportField.QUERY_NAME, ExportField.QUERY_NAME)),
        DelimitedOptions(hits, ()),
        DelimitedOptions(hits, None, ";"),
        DelimitedOptions(hits, None, ""),
    ):
        with pytest.raises(LocalError, match="distinct export fields"):
            bad.validate()
    assert DelimitedOptions(hsps, (ExportField.QUERY_SEQUENCE,)).needs_sequences
    assert DelimitedOptions(hsps, (ExportField.SUBJECT_SEQUENCE,)).needs_sequences
    DelimitedOptions(hsps, tuple(DelimitedOptions.available(hsps)), "\t").validate()
    assert DelimitedOptions(fields=[ExportField.QUERY_ID]).fields == (ExportField.QUERY_ID,)


def test_delimited_rows_quote_only_when_needed_and_end_with_crlf():
    options = DelimitedOptions(fields=(ExportField.SUBJECT_NAME, ExportField.QUERY_NAME))
    assert options.row(['a,"b"', "line\nnext"]) == '"a,""b""","line\nnext"\r\n'
    assert options.header == "subject_name,query_name\r\n"
    assert options.row(["plain", "tab\there", "semi;colon", ""]) == (
        "plain,tab\there,semi;colon,\r\n"
    )
    assert options.row(["cr\rhere"]) == '"cr\rhere"\r\n'
    tabbed = options.with_delimiter("\t")
    assert tabbed.row(["a\tb", "c,d"]) == '"a\tb"\tc,d\r\n'
    assert tabbed.header == "subject_name\tquery_name\r\n"
    assert (tabbed.semantics, tabbed.fields) == (options.semantics, options.fields)


def test_delimited_options_parse_from_the_wire():
    assert DelimitedOptions.from_json({}) == DelimitedOptions()
    parsed = DelimitedOptions.from_json(
        {"semantics": "hsps", "fields": ["subject_id", "hsp_evalue"]}, "\t"
    )
    assert parsed == DelimitedOptions(
        RowSemantics.HSPS, (ExportField.SUBJECT_ID, ExportField.EVALUE), "\t"
    )
    assert DelimitedOptions.from_json(parsed.to_json(), "\t") == parsed
    for bad in (None, {"semantics": "rows"}, {"fields": ["nope"]}, {"fields": "query_name"},
                {"fields": []}, {"fields": ["hsp_evalue"]}, {"delimiter": ";"},
                {"fields": ["query_name", "query_name"]}):
        with pytest.raises(LocalError):
            DelimitedOptions.from_json(bad)


def test_export_formats():
    assert [(f.value, f.extension, f.whole_run, f.delimiter) for f in ExportFormat] == [
        ("csv", "csv", False, ","), ("tsv", "tsv", False, "\t"), ("html", "html", False, None),
        ("xml", "xml", True, None), ("text", "txt", True, None), ("fasta", "fa", False, None),
        ("svg", "svg", False, None),
    ]
    assert [f.label for f in ExportFormat] == [
        "CSV", "TSV", "Offline HTML report", "Standard BLAST XML · all queries",
        "Raw BLAST pairwise text · all queries", "Full-length subject FASTA",
        "Graphical overview SVG",
    ]
    assert ExportFormat.TEXT.suggested_name(Program.BLASTX, "2026-11-25") == (
        "Kblast-local-blastx-2026-11-25.txt"
    )


# ---------------------------------------------------------------------- scope, sort


def test_hit_sorts_have_one_direction_each():
    assert {s.value: s.order_by for s in HitSort} == {
        "score": "h.bits DESC", "evalue": "h.evalue ASC", "identity": "b.identity DESC",
        "coverage": "h.coverage DESC", "name": "s.name COLLATE NOCASE ASC",
    }
    assert [s.descending for s in HitSort] == [True, False, True, True, False]


def test_result_scope_parses_and_reports_restriction():
    assert ResultScope.from_json({}) == ResultScope()
    assert not ResultScope().restricted
    scope = ResultScope.from_json({"query_id": "kb3", "filter": "abc", "selected": [4, 1, 4]})
    assert scope == ResultScope("kb3", "abc", frozenset({1, 4}))
    assert all(s.restricted for s in (
        ResultScope("kb1"), ResultScope(filter="x"), ResultScope(selected=frozenset()),
    ))
    assert ResultScope.from_json({"selected": []}).selected == frozenset()
    assert ResultScope(filter="x").for_query("kb9") == ResultScope("kb9", "x")
    for bad in (None, {"query_id": "q1"}, {"query_id": 3}, {"filter": None},
                {"selected": "1,2"}, {"selected": [0]}, {"selected": [1.0]},
                {"selected": [True]}, {"selected": ["1"]}, {"query": "kb1"}):
        with pytest.raises(LocalError):
            ResultScope.from_json(bad)


# -------------------------------------------------------------------- search request


def side(text="ACGT"):
    return {"input": {"kind": "paste", "text": text}}


def test_search_request_takes_templates_and_threads_from_preferences():
    preferences = Preferences(
        protein_template=NameTemplate(("locus_tag",)),
        nucleotide_template=NameTemplate(("accession",)),
        threads=3,
    )
    request = SearchRequest.from_json(
        {"program": "blastx", "query": side(), "subject": side("MKV")}, preferences
    )
    assert request.program is Program.BLASTX
    assert request.mode is OutputMode.ALIGNMENTS
    assert request.query.template == NameTemplate(("accession",))  # nucleotide query
    assert request.subject.template == NameTemplate(("locus_tag",))  # protein subject
    assert request.settings == SearchSettings(threads=3)
    assert (request.csv, request.csv_destination) == (None, None)
    request.validate()
    explicit = SearchRequest.from_json(
        {"program": "blastp", "query": side(), "subject": side(), "settings": {"threads": 1},
         "mode": "table", "discard_current": True},
        preferences,
    )
    assert (explicit.settings.threads, explicit.mode) == (1, OutputMode.TABLE)


def test_csv_only_requests_need_a_destination_and_fitting_fields():
    body = {"program": "blastp", "query": side(), "subject": side(), "mode": "csv"}
    with pytest.raises(LocalError, match="Choose a CSV destination and fields"):
        SearchRequest.from_json(body)
    with pytest.raises(LocalError, match="Choose a CSV destination and fields"):
        SearchRequest.from_json({**body, "csv": {}})
    with pytest.raises(LocalError, match="absolute path"):
        SearchRequest.from_json({**body, "csv": {}, "csv_destination": "out.csv"})
    with pytest.raises(LocalError, match="distinct export fields"):
        SearchRequest.from_json(
            {**body, "csv": {"fields": ["hsp_evalue"]}, "csv_destination": "/x/out.csv"}
        )
    request = SearchRequest.from_json(
        {**body, "csv": {"semantics": "hsps"}, "csv_destination": "/x/out.csv"}
    )
    assert request.csv == DelimitedOptions(RowSemantics.HSPS)
    assert request.csv_destination == Path("/x/out.csv")
    request.validate()
    with pytest.raises(LocalError, match="Choose a CSV destination and fields"):
        replace(request, csv_destination=None).validate()
    # Interactive modes ignore CSV members instead of failing on them.
    interactive = SearchRequest.from_json({**body, "mode": "table", "csv": {"fields": ["x"]}})
    assert interactive.csv is None


@pytest.mark.parametrize(
    "change",
    [
        {"program": "psiblast"},
        {"program": None},
        {"mode": "graph"},
        {"query": None},
        {"subject": {"input": {"kind": "saved", "id": "x"}}},
        {"settings": {"evalue": 10}},
        {"settings": []},
        {"task": "megablast"},
    ],
)
def test_malformed_search_requests_are_refused(change):
    body = {"program": "blastp", "query": side(), "subject": side(), **change}
    with pytest.raises(LocalError):
        SearchRequest.from_json(body)


# ----------------------------------------------------------------------- preferences


def test_preferences_defaults_and_file_round_trip(tmp_path):
    defaults = Preferences()
    assert defaults.to_json() == {
        "schema": 1, "blast_folder": None, "use_shared_resources": True,
        "protein_template": {"fields": ["gene", "product", "locus_tag"], "delimiter": " | "},
        "nucleotide_template": {"fields": ["record name", "description"], "delimiter": " | "},
        "threads": 1,
    }
    assert Preferences.load(tmp_path) == defaults  # no file yet
    chosen = Preferences("/opt/blast/bin", False, NameTemplate(("gene",), "-"),
                         NameTemplate(("accession",)), 8)
    chosen.save(tmp_path)
    assert Preferences.load(tmp_path) == chosen
    assert [p.name for p in tmp_path.iterdir()] == ["preferences.json"]
    assert stat.S_IMODE((tmp_path / "preferences.json").stat().st_mode) == 0o600
    assert (chosen.template(PROTEIN), chosen.template(NUCLEOTIDE)) == (
        NameTemplate(("gene",), "-"), NameTemplate(("accession",)),
    )


@pytest.mark.parametrize(
    "text",
    ["", "{", "[]", '{"schema": 2}', '{"schema": 1, "threads": 0}',
     '{"schema": 1, "blast_folder": "relative/bin"}',
     '{"schema": 1, "use_shared_resources": "yes"}',
     '{"schema": 1, "protein_template": {"fields": ["accession"]}}'],
)
def test_unreadable_preferences_fall_back_to_defaults(tmp_path, text):
    (tmp_path / "preferences.json").write_text(text)
    assert Preferences.load(tmp_path) == Preferences()


def test_preferences_wire_update_validates_and_leaves_the_toolchain_keys_alone():
    stored = Preferences("/opt/blast/bin", False)
    assert stored.wire() == {
        "threads": 1,
        "protein_template": {"fields": ["gene", "product", "locus_tag"], "delimiter": " | "},
        "nucleotide_template": {"fields": ["record name", "description"], "delimiter": " | "},
    }
    updated = stored.updated(
        {"threads": 4, "nucleotide_template": {"fields": ["accession"], "delimiter": ":"}}
    )
    assert updated == replace(
        stored, threads=4, nucleotide_template=NameTemplate(("accession",), ":")
    )
    assert stored.updated({}) == stored
    for bad in ({"threads": 0}, {"threads": "4"}, {"blast_folder": "/x"},
                {"protein_template": {"fields": ["accession"]}},
                {"nucleotide_template": {"fields": ["gene"]}},
                {"protein_template": {"fields": ["gene"], "delimiter": "\n"}}, None):
        with pytest.raises(LocalError):
            stored.updated(bad)
    with pytest.raises(LocalError, match="Thread count must be positive"):
        Preferences(threads=0).validate()


# ------------------------------------------------------------- errors and cancellation


def test_error_bodies_and_statuses():
    plain = LocalError("Something the user can fix.")
    assert (str(plain), plain.status, plain.to_json()) == (
        "Something the user can fix.", 400, {"error": "Something the user can fix."},
    )
    detailed = LocalError("Failed.", details="stderr text")
    assert detailed.to_json() == {"error": "Failed.", "details": "stderr text"}
    assert LocalError("x", details="").details is None
    assert m.NotFound("gone").status == 404
    busy = m.Busy("OP", m.OperationKind.SEARCH, "Running blastp")
    assert busy.status == 409
    assert busy.to_json()["busy"] == {
        "operation_id": "OP", "kind": "search", "stage": "Running blastp",
    }
    conflict = m.NameConflict(Role.QUERY, ITEM, "Mine", True)
    assert conflict.status == 409
    assert conflict.to_json() == {
        "error": "A saved item named “Mine” already exists. Choose Replace or another name.",
        "conflict": {"role": "query", "id": ITEM, "name": "Mine", "in_use": True},
    }
    assert m.NameConflict("query", ITEM, "Mine", False, "Taken.").message == "Taken."
    pinned = m.ItemInUse(ITEM, "Mine")
    assert (pinned.status, pinned.to_json()["pinned"]) == (409, {"id": ITEM, "name": "Mine"})
    discard, dismiss = m.HoldsResult("R", True), m.HoldsResult("R", False)
    assert (discard.status, dismiss.status) == (409, 409)
    assert discard.to_json()["holds_result"] == {"id": "R", "discardable": True}
    assert dismiss.to_json()["holds_result"] == {"id": "R", "discardable": False}
    assert discard.message != dismiss.message
    expired = m.ResultExpired("R")
    assert (expired.status, expired.to_json()["expired"]) == (410, {"result": "R"})
    # One distinguishing member per refusal, so the page can branch on it.
    members = [set(e.to_json()) - {"error"} for e in (busy, conflict, pinned, discard, expired)]
    assert members == [{"busy"}, {"conflict"}, {"pinned"}, {"holds_result"}, {"expired"}]


def test_cancellation_token():
    token = Cancellation()
    assert token.cancelled is False
    token.check()  # no effect before cancellation
    token.cancel()
    token.cancel()  # repeated cancellation is safe
    assert token.cancelled is True
    with pytest.raises(Cancelled):
        token.check()
    with pytest.raises(Cancelled):
        token.check()
    assert Cancellation().cancelled is False  # tokens are independent


def test_cancellation_is_not_a_user_error_and_crosses_threads():
    assert not issubclass(Cancelled, LocalError)
    assert not issubclass(LocalError, Cancelled)
    token, seen = Cancellation(), []

    def worker():
        try:
            while True:
                token.check()
                started.set()
        except Cancelled:
            seen.append("cancelled")

    started = threading.Event()
    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(5)
    token.cancel()
    thread.join(5)
    assert seen == ["cancelled"] and not thread.is_alive()

    # Wrapping user errors with context must let a cancellation through unchanged.
    def stage():
        try:
            token.check()
        except LocalError as exc:  # pragma: no cover - must not match
            raise LocalError(f"wrapped: {exc}") from exc

    with pytest.raises(Cancelled):
        stage()
