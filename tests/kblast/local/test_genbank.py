"""Whole GenBank records, trusted supplied proteins and translation of annotated CDSs."""

import hashlib
from itertools import product

import pytest

from kblast.local.models import LocalError, NameTemplate

from .parser_support import (
    INDENT,
    NUCLEOTIDE,
    PROTEIN,
    Case,
    digest,
    failure,
    first_sequence,
    gb,
    genbank_corpus,
    import_text,
    notes,
    outcome,
    qualifier,
    record,
)


def test_supplied_translation_is_trusted_verbatim(tmp_path):
    location = "join(UNKNOWN:900..999,order(10,20))"
    lines = (
        "/pseudo",
        "/transl_table=99",
        "/codon_start=99",
        "/transl_except=(pos:1,aa:Sec)",
        '/product="a wrapped',
        'product"',
        '/translation="mK W',
        'A*"',
    )
    data = import_text(tmp_path, gb("A", location, "".join(map(qualifier, lines))))
    assert first_sequence(data) == "mKWA*"
    row = record(data)
    assert row.name == "abc | a wrapped product"
    p = row.provenance
    assert p.record == "TEST" and p.source == "fixture.gbk" and p.location == location
    assert p.supplied_translation and p.processing_notes is None
    assert p.qualifiers == {
        "gene": ["abc"],
        "product": ["a wrapped product"],
        "translation": ["mK WA*"],
        "pseudo": [""],
        "transl_table": ["99"],
        "codon_start": ["99"],
        "transl_except": ["(pos:1,aa:Sec)"],
    }
    assert p.record_fields["record identifier"] == "TEST001"
    for literal in ("mX_Junk?", "m>\u0301", "M\u200bK", "m*é1"):
        source = gb("", "REMOTE:999..1000", qualifier(f'/translation="{literal}"'))
        assert first_sequence(import_text(tmp_path, source)) == literal


@pytest.mark.parametrize(
    ("dna", "location", "setting", "expected"),
    [
        ("ATGAAATAA", "1..9", "", "MK"),
        ("TTATTTCAT", "complement(1..9)", "", "MK"),
        ("AAATAACCCATG", "join(10..12,1..6)", "", "MK"),
        ("AATGAAACC", "<1..>9", "/codon_start=2", "MK"),
        ("CCGTGAAA", "1..8", "/codon_start=3", "VK"),
        ("ATGGCNTAA", "1..9", "", "MA"),
        ("ATGAANTAA", "1..9", "", "MX"),
        ("GTGAAATAA", "1..9", "/transl_table=11", "MK"),
        ("ATGTGATAA", "1..9", "/transl_table=4", "MW"),
        ("ATATGAAGA", "1..9", "/transl_table=2", "MW"),
        ("CTGTTT", "<1..6", "", "LF"),
        ("AAACAG", "complement(1..>6)", "", "LF"),
        ("GTGAAA", ">1..6", "/transl_table=11", "VK"),
        ("YTGAAA", "1..6", "", "MK"),
        ("auGaaauaa", "join(1,join(2..3,complement(complement(4..9))))", "", "MK"),
    ],
)
def test_derivation_table(tmp_path, dna, location, setting, expected):
    text = gb(dna, location, qualifier(setting) if setting else "")
    data = import_text(tmp_path, text)
    assert first_sequence(data) == expected
    assert record(data).provenance.location == location
    assert not record(data).provenance.supplied_translation
    assert notes(data)[0].startswith("Derived complete codons using genetic code ")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("offset", [1, 2, 3])
@pytest.mark.parametrize("remainder", [0, 1, 2])
def test_invalid_bases_in_derived_cds(tmp_path, reverse, offset, remainder):
    bases = "A" * (offset - 1) + "ATG" + "C" * remainder
    location = f"2..{len(bases) + 1}"
    if reverse:
        location = f"complement({location})"
    settings = qualifier(f"/codon_start={offset}")

    def source(cds, quals):
        if reverse:
            cds = cds.translate(str.maketrans("ACGT", "TGCA"))[::-1]
        return gb("?" + cds + "?", location, quals)

    assert first_sequence(import_text(tmp_path, source(bases, settings))) == "M"
    for i in range(len(bases)):
        invalid = bases[:i] + "?" + bases[i + 1:]
        with pytest.raises(LocalError, match=r"Invalid nucleotide in CDS\. No item was imported\."):
            import_text(tmp_path, source(invalid, settings))
    trusted = settings + qualifier('/translation="mK"')
    assert first_sequence(import_text(tmp_path, source("?" * len(bases), trusted))) == "mK"


@pytest.mark.parametrize(
    ("dna", "location", "settings", "reason"),
    [
        *[
            ("ATGAAATAA", "1..9", ["/" + key], f"/{key} prevents reliable derivation")
            for key in (
                "transl_except",
                "exception",
                "ribosomal_slippage",
                "trans_splicing",
                "artificial_location",
            )
        ],
        ("ATGAAATAA", "1..9", ["/transl_table=33"], "Unsupported genetic code 33"),
        *[
            ("ATGAAATAA", location, [], "Unsupported CDS location")
            for location in (
                "order(1..3,4..9)",
                "REMOTE:1..9",
                "1^2",
                "(1.3)..9",
                "join(1..3)",
                "4..2",
                "0",
            )
        ],
        ("ATGAAATAA", "1..99", [], "CDS coordinates exceed the available ORIGIN sequence."),
        ("ATGAAATAA", "1..9", ["/codon_start=4"], "Invalid /codon_start"),
        ("ATGAAATAA", "1..9", ["/codon_start=1"] * 2, "Ambiguous repeated /codon_start"),
        ("ATGAAATAA", "1..9", ["/transl_table=1"] * 2, "Ambiguous repeated /transl_table"),
        ("AT", "1..2", [], "CDS does not encode a complete amino acid."),
        ("TAA", "1..3", [], "CDS does not encode a complete amino acid."),
        ("A", "1", ["/codon_start=2"], "CDS is shorter than /codon_start."),
        ("ATG?AATAA", "1..9", [], "Invalid nucleotide in CDS."),
        ("ATG?AATAA", "complement(1..9)", [], "Invalid nucleotide in CDS."),
        ("", "1..9", [], "No supplied translation or ORIGIN sequence."),
        ("", "1", ['/translation=""'], "Sequence is empty."),
        ("", "1", ['/translation="K"', '/translation="K"'], "Multiple /translation qualifiers"),
        ("", "1", ['/translation=">́"'], "Supplied translation contains a FASTA delimiter or NUL."),
        (
            "",
            "1",
            ['/translation="M\0K"'],
            "Supplied translation contains a FASTA delimiter or NUL.",
        ),
    ],
)
def test_derivation_fails_closed(tmp_path, dna, location, settings, reason):
    quals = qualifier('/locus_tag="tag1"') + "".join(map(qualifier, settings))
    msg = failure(lambda: import_text(tmp_path, gb(dna, location, quals)))
    assert msg.startswith("Could not import fixture.gbk: Record TEST: CDS tag1: ")
    assert reason in msg
    assert msg.endswith(" No item was imported.")


@pytest.mark.parametrize(
    ("dna", "expected"),
    [
        ("GTGAAATAA", "VK"),
        ("GCGAAA", "AK"),
        ("ATGAAA", "MK"),
        ("ATGAAAC", "MK"),
        ("ATGAAACC", "MK"),
        ("ATGNNNTAA", "MX"),
        ("NNNAAATAA", "XK"),
        ("ATGTANTAA", "MX"),
        ("ATGTAAGGGTAA", "M*G"),
        ("ATGTAATAA", "M*"),
    ],
)
def test_permissive_derivation(tmp_path, dna, expected):
    data = import_text(tmp_path, gb(dna, f"1..{len(dna)}", qualifier("/pseudo")))
    assert first_sequence(data) == expected
    extra = len(dna) % 3
    assert notes(data)[1:] == (
        [f"Discarded {extra} incomplete trailing CDS nucleotides."] if extra else []
    )
    if dna == "GTGAAATAA":
        assert first_sequence(import_text(tmp_path, gb("TTATTTCAC", "complement(1..9)"))) == "VK"


def test_nucleotide_ignores_unusable_cds(tmp_path):
    source = gb("atgAAAtAa", "UNKNOWN:99..999", qualifier("/transl_except=(pos:1,aa:Sec)"))
    data = import_text(tmp_path, source, NUCLEOTIDE)
    assert first_sequence(data) == "atgAAAtAa"
    assert record(data).name == "TEST | Test record."
    assert not record(data).provenance.qualifiers
    numbered = source.replace("atgAAAtAa", "atg½AAA١\u0301tAa")
    assert first_sequence(import_text(tmp_path, numbered, NUCLEOTIDE)) == "atgAAAtAa"
    for declared, expected_error in ((1, "ORIGIN length"), (2, 'incompatible symbol "é"')):
        utf8 = gb("é").replace("1 bp", f"{declared} bp")
        assert expected_error in failure(lambda utf8=utf8: import_text(tmp_path, utf8, NUCLEOTIDE))


def test_wrapped_fields_locations_repeated_qualifiers_and_fallbacks(tmp_path):
    text = gb("ATGAAATAA", "join(1..3,\n" + INDENT + "4..9)", qualifier('/gene="second"'))
    text = text.replace("Test record.", "Test\n            record.")
    data = import_text(tmp_path, text + text, template=NameTemplate((), ""))
    for identifier in ("kb1", "kb2"):
        row = record(data, identifier)
        assert row.name == "TEST:CDS1:join(1..3,4..9)"
        assert row.provenance.qualifiers["gene"] == ["abc", "second"]
        assert row.provenance.record_fields["description"] == "Test record."
    assert (
        record(import_text(tmp_path, text, NUCLEOTIDE, template=NameTemplate((), ""))).name
        == "TEST"
    )


def test_scanner_reports_malformed_records(tmp_path):
    base = gb("ATGAAATAA")
    for text, reason in (
        ("LOCUS short\n", "Malformed LOCUS line."),
        (base.replace("9 bp", "9 aa"), "GenPept amino-acid records"),
        (base.replace("     CDS ", "     gene "), "There are no CDS features."),
        (base.removesuffix("//\n"), "Record TEST is incomplete (missing //)."),
        (base.removesuffix("//\n") + base, "Record TEST is missing its // terminator."),
        (base + "unexpected\n", "Expected a LOCUS line between GenBank records."),
        (gb("AAA", qualifiers=qualifier('/note="open')), "unterminated /note qualifier."),
        (
            gb("AAA", qualifiers=qualifier('/note="closed" trailing')),
            "Unexpected text after a quoted qualifier",
        ),
    ):
        msg = failure(lambda text=text: import_text(tmp_path, text))
        assert reason in msg and msg.endswith(" No item was imported.")


def test_escaped_quotes_and_400k_line(tmp_path):
    quals = qualifier('/product="a ""quoted""') + qualifier('product"')
    assert (
        record(import_text(tmp_path, gb("ATGAAATAA", qualifiers=quals))).name
        == 'abc | a "quoted" product'
    )
    long = "ACGT" * 100_000
    data = import_text(tmp_path, f">long\n{long}\n", NUCLEOTIDE)
    assert (
        hashlib.sha256(first_sequence(data).encode()).digest()
        == hashlib.sha256(long.encode()).digest()
    )
    assert record(data).length == 400_000


def test_seeded_genbank_reference_digest(tmp_path):
    assert digest([outcome(tmp_path, case) for case in genbank_corpus(931, 64)]) == (
        "946bff2cc015f280024e525ab701a7bcfc7cd8893bb5461a35689978fc5c882d"
    )


def test_each_ambiguous_codon_under_the_four_codes(tmp_path):
    codons = ("".join(codon) for codon in product("ACGTRYMKBDHVNSW", repeat=3))
    dna = "AAA" + "".join(codons) + "AAA"
    cases = [
        Case(gb(dna, f"1..{len(dna)}", qualifier(f"/transl_table={code}")), PROTEIN)
        for code in (1, 2, 4, 11)
    ]
    assert digest([outcome(tmp_path, case) for case in cases]) == (
        "aea223dcd3030c9c7256b2b3939ff66aef09036291794f994d4784bb67ff7a14"
    )


def test_nesting_is_independent_of_the_python_call_stack(tmp_path):
    deep = "complement(" * 1201 + "join(1,2..3)" + ")" * 1201
    assert first_sequence(import_text(tmp_path, gb("CAT", deep))) == "M"
