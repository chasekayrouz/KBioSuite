"""FASTA and raw-paste behavior at the canonical import boundary."""

import pytest

from kblast.local.sequences import SequenceReader

from .parser_support import (
    NUCLEOTIDE,
    PROTEIN,
    digest,
    failure,
    fasta_corpus,
    first_sequence,
    import_paste,
    import_text,
    notes,
    outcome,
    record,
    sequences,
)


def test_full_duplicate_long_untrusted_headers_and_raw_paste(tmp_path):
    header = 'same | full, "header" <script>alert(1)</script> ' + "long" * 300 + "  "
    data = import_text(tmp_path, f">{header}\nMKWA\nAA\n>{header}\nMKWAAA\n", name="fixture.fa")
    with SequenceReader(data) as reader:
        rows = reader.page()
        assert [(row.id, row.name) for row in rows] == [("kb1", header), ("kb2", header)]
        assert [reader.sequence(row) for row in rows] == ["MKWAAA", "MKWAAA"]
        provenance = reader.info("kb2", metadata=True).provenance
    assert (provenance.record, provenance.original_header) == ("same", header)
    raw = import_paste(tmp_path, "MKW\n\nAAA")
    assert raw.manifest.sequence_count == 1
    assert record(raw).name == "unnamed"
    assert record(raw).provenance.source == "Pasted input"
    assert first_sequence(raw) == "MKWAAA"
    assert "Raw sequence and FASTA headers cannot be mixed" in failure(
        lambda: import_paste(tmp_path, "MK\nAA>broken")
    )


def test_recovered_header_boundary_and_underscore_truncation(tmp_path):
    data = import_text(
        tmp_path,
        ">first complete header\nmkwx>second complete header\nACdx_Label\nSHOULDNOTAPPEND\n"
        ">third\nmxxk\n",
    )
    assert sequences(data) == ["MKWX", "ACDX", "MXXK"]
    assert record(data, "kb2").name == "second complete header"
    assert notes(data, "kb2") == [
        "Recovered FASTA header without a preceding newline.",
        'Truncated at incompatible symbol "_", sequence position 5; discarded 21 '
        "non-whitespace characters through the end of this record.",
    ]


def test_formatting_cleanup_and_complete_alphabets(tmp_path):
    formatted = (
        "\ufeff; conventional comment\r\n\r\n  >protein\r\n 1 abcd efgh\tijkl 12\r\n"
        "; ignore comment\r\nmnopqr-stuv.wxyz*\r\n"
    )
    data = import_text(tmp_path, formatted)
    assert first_sequence(data) == "ABCDEFGHIJKLMNOPQRSTUVWXYZ*"
    assert notes(data) == [
        "Removed 2 alignment gap characters (- or .).",
        "Removed 3 numeric formatting characters.",
    ]
    data = import_text(tmp_path, "\ufeff>nucleotide\nacgtu ryswk\tmbdhvn\n- . 123\n", NUCLEOTIDE)
    assert first_sequence(data) == "ACGTURYSWKMBDHVN"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("mkwxLabel", "MKWXLABEL"),
        ("mkwx_Label", "MKWX"),
        ("mX?AAAA\nMKW", "MX"),
        ("ACD🙂EFG", "ACD"),
        ("MKW*", "MKW*"),
        ("x*joxu", "X*JOXU"),
    ],
)
def test_truncation_table(tmp_path, body, expected):
    assert first_sequence(import_text(tmp_path, f">synthetic\n{body}\n")) == expected


@pytest.mark.parametrize(
    ("body", "molecule", "reason"),
    [
        (
            ">bad header\n_Junk\n",
            PROTEIN,
            'Record bad header: no usable protein sequence before incompatible symbol "_" at '
            "sequence position 1. Check the selected type and source sequence.",
        ),
        (
            ">good\nMKW\n>empty\n???\n",
            PROTEIN,
            'Record empty: no usable protein sequence before incompatible symbol "?" at sequence '
            "position 1. Check the selected type and source sequence.",
        ),
        (">\nMKW\n", PROTEIN, "A FASTA header is empty. Give the record a name."),
        (
            ">wrong type\nACGT - .2 E\n",
            NUCLEOTIDE,
            'Record wrong type: incompatible symbol "E" near sequence position 5 for selected '
            "nucleotide type. This may be protein input; check the selected type and source sequence.",
        ),
        ("  ; only a comment\n\n", PROTEIN, "The input is empty."),
    ],
)
def test_failure_messages(tmp_path, body, molecule, reason):
    msg = failure(lambda: import_text(tmp_path, body, molecule, "sample.fa"))
    assert msg == f"Could not import sample.fa: {reason} No item was imported."


def test_truncation_counts_scalars_and_never_rejoins(tmp_path):
    data = import_paste(tmp_path, ">a\nm- .2K\u200bx\u0301x-3\n\t ._Q\n; ignored\n>\u00e9\nA*")
    assert sequences(data) == ["MKX", "A*"]
    assert notes(data) == [
        "Removed 2 alignment gap characters (- or .).",
        "Removed 1 numeric formatting characters.",
        'Truncated at incompatible symbol "\\u{0301}", sequence position 4; discarded 7 '
        "non-whitespace characters through the end of this record.",
    ]


def test_headers_comments_and_bom_at_grapheme_boundaries(tmp_path):
    data = import_text(tmp_path, "\ufeff\ufeff; comment\n \u0301>x\nMK>\u0301label\n\ufeff>z\nA\n")
    assert sequences(data) == ["MK", "A"]
    assert record(data).name == "x"
    assert notes(data)[0].startswith('Truncated at incompatible symbol ">", sequence position 3;')
    assert "Expected a FASTA header" in failure(lambda: import_text(tmp_path, ">\u0301x\nAA"))


def test_seeded_fasta_reference_digest(tmp_path):
    cases = fasta_corpus(173, 64)
    assert digest([outcome(tmp_path, case) for case in cases]) == (
        "fafb3ef0a60ac42c01c29cfbc94f2e81c7ddb599546cfe1b68fbd09a2b6debc6"
    )
