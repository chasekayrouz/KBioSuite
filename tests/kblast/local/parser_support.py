"""Helpers of the Local BLAST parser tests: tiny GenBank text, one-call imports and seeded
corpora.

The corpora exist to pin behavior that was compared with the reference implementation: each
is built from a seed by the generator of ``synthetic``, so the same documents can be produced
again and handed to the reference. A test then asserts the digest of everything the import
produced (canonical FASTA, index rows, provenance, error text). GenBank and FASTA text is
assembled from parts at run time; no sequence file or residue run is committed.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from kblast.local.models import (
    Cancellation,
    Dataset,
    FilesInput,
    LocalError,
    Molecule,
    NameTemplate,
    PasteInput,
    Role,
)
from kblast.local.sequences import SequenceReader, import_input

from . import synthetic

PROTEIN, NUCLEOTIDE = Molecule.PROTEIN, Molecule.NUCLEOTIDE
INDENT = " " * 21  # qualifier text begins in column 22
HEADER_KEY = "LOCUS"
SEQUENCE_KEY = "ORIGIN"
NUCLEOTIDES = "ACGT"
AMBIGUOUS = "RYSWKMBDHVN"


def gb(dna: str, location: str = "1..9", qualifiers: str = "", locus: str = "TEST") -> str:
    """One GenBank record with a single CDS, as the reference tests build it
    (``reference tests ParserTests.swift:23-27``). ``qualifiers`` holds complete lines."""
    return (
        f"{HEADER_KEY}       {locus} {len(dna)} bp DNA circular\n"
        "DEFINITION  Test record.\n"
        "ACCESSION   TEST001\n"
        "FEATURES             Location/Qualifiers\n"
        f"     CDS             {location}\n"
        f'{INDENT}/gene="abc"\n'
        f"{qualifiers}{SEQUENCE_KEY}\n"
        f"        1 {dna}\n"
        "//\n"
    )


def qualifier(text: str) -> str:
    """One qualifier line for ``gb``."""
    return f"{INDENT}{text}\n"


def import_files(
    directory: Path,
    documents: list[tuple[str, str | bytes]],
    molecule: Molecule = PROTEIN,
    template: NameTemplate | None = None,
    role: Role = Role.QUERY,
    cancel: Cancellation | None = None,
    retain=None,
) -> Dataset:
    """Write ``(name, content)`` documents below ``directory`` and import them together."""
    inputs = directory / f"inputs-{uuid.uuid4().hex}"
    inputs.mkdir(parents=True)
    paths = []
    for name, content in documents:
        path = inputs / name
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        paths.append(path)
    return import_input(
        FilesInput(tuple(paths)),
        molecule,
        role,
        template or NameTemplate.default(molecule),
        directory / f"item-{uuid.uuid4().hex}",
        cancel or Cancellation(),
        retain,
    )


def import_text(
    directory: Path,
    text: str | bytes,
    molecule: Molecule = PROTEIN,
    name: str = "fixture.gbk",
    template: NameTemplate | None = None,
) -> Dataset:
    """Import one file holding ``text`` (the reference tests' ``importText``)."""
    return import_files(directory, [(name, text)], molecule, template)


def import_paste(directory: Path, text: str, molecule: Molecule = PROTEIN) -> Dataset:
    return import_input(
        PasteInput(text),
        molecule,
        Role.QUERY,
        NameTemplate.default(molecule),
        directory / f"paste-{uuid.uuid4().hex}",
        Cancellation(),
    )


def sequences(dataset: Dataset) -> list[str]:
    with SequenceReader(dataset) as reader:
        return [reader.sequence(info) for info in reader.each()]


def first_sequence(dataset: Dataset) -> str:
    with SequenceReader(dataset) as reader:
        return reader.sequence(reader.info("kb1"))


def record(dataset: Dataset, identifier: str = "kb1"):
    """The index row with its provenance."""
    with SequenceReader(dataset) as reader:
        return reader.info(identifier, metadata=True)


def notes(dataset: Dataset, identifier: str = "kb1") -> list[str]:
    return record(dataset, identifier).provenance.processing_notes or []


def failure(run) -> str:
    """The message of the ``LocalError`` that ``run`` must raise."""
    try:
        run()
    except LocalError as exc:
        return exc.message
    raise AssertionError("the import did not fail")


# ------------------------------------------------------------------- seeded corpora


class Dice:
    """Deterministic choices from the 64-bit generator of ``synthetic``; independent of the
    ``random`` module, so a corpus is the same on every interpreter."""

    def __init__(self, seed: int):
        self.state = seed & synthetic.MASK

    def below(self, bound: int) -> int:
        self.state = (self.state * synthetic.MULTIPLIER + synthetic.INCREMENT) & synthetic.MASK
        return (self.state >> 32) % bound

    def pick(self, items):
        return items[self.below(len(items))]

    def chance(self, percent: int) -> bool:
        return self.below(100) < percent

    def text(self, alphabet, length: int) -> str:
        return "".join(self.pick(alphabet) for _ in range(length))


def scalars(*points: int) -> list[str]:
    return [chr(point) for point in points]


# Code points whose handling differs between Swift and Python string operations: white space
# of both classes, the C0 separators Python strips, line breaks, marks that join a neighbor,
# canonical equivalents of ASCII, numerics of other scripts, Hangul jamo, regional
# indicators and noncharacters.
ODD = scalars(
    0x09, 0x0B, 0x0C, 0x0D, 0x1C, 0x1F, 0x00, 0x7F, 0x85, 0xA0, 0x1680, 0x2003, 0x200B, 0x2028,
    0x2029, 0x202F, 0x3000, 0xFEFF, 0x0301, 0x0338, 0x20DD, 0x0903, 0xFE0F, 0x200C, 0x0E33,
    0x1F3FB, 0x0600, 0x06DD, 0x212A, 0x037E, 0x1FEF, 0xE9, 0xDF, 0x3A9, 0x226F, 0x1100, 0x1161,
    0x11A8, 0xAC00, 0xAC01, 0x1F1E6, 0x1F1FA, 0x1F600, 0x661, 0xBD, 0x2460, 0x4E00, 0xFF11,
    0xE000, 0xFFFE, 0x10FFFF,
)
PUNCTUATION = list(">;=/\"()., <-*_'\\`|:?#+")
LETTERS = list(synthetic.ALPHABET + "BJOUXZ" + "acgtnxu")
DIGITS = list("0123456789")


def text_corpus(seed: int, count: int) -> list[str]:
    """Short strings mixing ASCII, delimiters, digits and ``ODD`` code points."""
    dice = Dice(seed)
    pools = (LETTERS, LETTERS, PUNCTUATION, PUNCTUATION, ODD, ODD, ODD, DIGITS)
    prefixes = ("", "", "", ">", ";", HEADER_KEY + " ", "//", '"', "+", "-", "complement(")
    corpus = []
    for _ in range(count):
        length = dice.pick((0, 1, 2, 3, 5, 8, 14, 24))
        body = "".join(dice.pick(dice.pick(pools)) for _ in range(length))
        if dice.chance(8):
            body = dice.text(DIGITS, dice.pick((1, 3, 18, 19, 20)))
        corpus.append(dice.pick(prefixes) + body + dice.pick(("", "", "", ")", "*", "\r", ">")))
    return corpus


@dataclass(frozen=True)
class Case:
    """One import of a corpus: a file (``paste`` false) or pasted text."""

    text: str
    molecule: Molecule
    paste: bool = False
    fields: tuple[str, ...] | None = None
    delimiter: str = " | "
    name: str = "corpus.txt"

    @property
    def template(self) -> NameTemplate:
        if self.fields is None:
            return NameTemplate.default(self.molecule)
        return NameTemplate(self.fields, self.delimiter)


def _residue_line(dice: Dice, molecule: Molecule, rough: bool) -> str:
    residues = LETTERS if molecule is PROTEIN else list(NUCLEOTIDES + "U" + AMBIGUOUS + "acgtn")
    line = []
    for _ in range(dice.pick((0, 1, 4, 12, 60, 80))):
        roll = dice.below(100)
        if roll < 86 or (not rough and roll < 97):
            line.append(dice.pick(residues))
        elif roll < 93:
            line.append(dice.pick(list(" \t-.") + DIGITS))
        elif roll < 97:
            line.append(dice.pick(PUNCTUATION + ODD))
        else:
            line.append(dice.pick(LETTERS))
    return dice.pick(("", "", " ", " \t")) + "".join(line)


def _header(dice: Dice, rough: bool) -> str:
    if rough and dice.chance(8):
        return ">" + dice.pick(("", " ", "\t", " ", "​", "\x0b"))
    if rough and dice.chance(12):
        return ">" + "".join(dice.pick(dice.pick((LETTERS, PUNCTUATION, ODD))) for _ in range(6))
    names = ("seq", "sp|P1|X", "a b c", "dup", "x>y", " lead", "tab\tname", "café prot")
    return ">" + dice.pick(names) + str(dice.below(4))


def fasta_corpus(seed: int, count: int) -> list[Case]:
    """FASTA and raw documents: wrapped records, comments, blank lines, mixed line endings,
    byte order marks, concatenated headers, formatting characters and incompatible symbols."""
    dice = Dice(seed)
    oddities = (
        "", " ", " ;c", ";comment", ";́x", " ́>x", "﻿>bom", "﻿",
        ">́x", "؀>x", "a>b", ";", "\x1c",
    )
    corpus = []
    for _ in range(count):
        molecule = PROTEIN if dice.chance(65) else NUCLEOTIDE
        rough = dice.chance(40)
        parts = ["﻿"] if dice.chance(12) else []
        if dice.chance(75):
            parts.append(_header(dice, rough) + "\n")
        for _ in range(dice.pick((1, 2, 3, 6, 12))):
            roll = dice.below(100)
            if roll < 25:
                line = _header(dice, rough)
            elif roll < 31:
                line = ";" + dice.text(LETTERS, 5)
            elif roll < 35 and rough:
                line = dice.pick(oddities)
            else:
                line = _residue_line(dice, molecule, rough)
            parts.append(line + dice.pick(("\n", "\n", "\n", "\r\n", "\r\n", "\r", "\n\n", "")))
        corpus.append(Case("".join(parts), molecule, paste=dice.chance(30)))
    return corpus


def _dna(dice: Dice, length: int, rough: bool) -> str:
    bases = []
    for _ in range(length):
        roll = dice.below(100)
        if roll < 92 or not rough:
            bases.append(dice.pick(NUCLEOTIDES))
        elif roll < 97:
            bases.append(dice.pick(AMBIGUOUS + "U"))
        else:
            bases.append(dice.pick(list("EFILPQ?*-. 5") + ODD))
    text = "".join(bases)
    return text.lower() if dice.chance(50) else text


def _range(dice: Dice, length: int, rough: bool) -> str:
    low, high = sorted((1 + dice.below(max(1, length)), 1 + dice.below(max(1, length))))
    if rough and dice.chance(10):
        low, high = high + 1, low
    if dice.chance(8):
        return str(low)
    start = ("<" if dice.chance(15) else "") + str(low)
    return start + ".." + (">" if dice.chance(15) else "") + str(high)


BROKEN_LOCATIONS = (
    "order(1..3,4..6)", "EXLOC1.1:1..9", "1^2", "(1.3)..9", "join(1..3)", "join()",
    "complement()", "complement(1..3", "join(1..3,4..6))", "", "join(1..3,,4..6)",
    "complement(́1..3)", "join(1..3́,4..6)", "complement(1..3)́", "0..3",
    "join(1..3,(4..6))", "JOIN(1..3,4..6)", "complement (1..9)", "join(1..3, 4..6)", "1...9",
    "1..99999999999999999999", "+1..9", "1١..9", "<>1",
)


def _location(dice: Dice, length: int, rough: bool, depth: int = 0) -> str:
    if rough and dice.chance(18):
        return dice.pick(BROKEN_LOCATIONS)
    roll = dice.below(100)
    if depth < 3 and roll < 20:
        return "complement(" + _location(dice, length, rough, depth + 1) + ")"
    if depth < 3 and roll < 40:
        parts = [_location(dice, length, rough, depth + 1) for _ in range(dice.pick((2, 2, 3)))]
        return "join(" + ",".join(parts) + ")"
    return _range(dice, length, rough)


def _qualifiers(dice: Dice, rough: bool) -> list[str]:
    values = (
        "abc", "hypothetical protein", "x=y", "a/b", "café", "café", "KK", "",
        "a,b;c", "<i>x</i>",
    )
    lines = []
    for _ in range(dice.pick((0, 1, 2, 3, 5))):
        kind = dice.below(13)
        if kind < 3:
            name = ("gene", "locus_tag", "protein_id")[kind]
            lines.append(f'/{name}="{dice.pick(values)}"')
        elif kind == 3:
            lines += ['/product="a wrapped', dice.pick(('product"', 'pro""duct"', '"'))]
        elif kind == 4:
            choices = ['/note="with ""quotes"" inside"', '/note=""', '/note', "/note=bare text"]
            if rough:
                choices += ['/note="unterminated', '/note="x" y', "/=x"]
            lines.append(dice.pick(choices))
        elif kind == 5:
            lines += ['/note="line one', "line two", 'end"']
        elif kind == 6:
            lines.append("/pseudo")
        elif kind == 7:
            good = ("1", "2", "4", "11", "11")
            bad = ("33", "0", '"11"', " 11", "abc", "", "011", "+4")
            lines.append("/transl_table=" + dice.pick(bad if rough and dice.chance(40) else good))
        elif kind == 8:
            good = ("1", "1", "2", "3")
            bad = ("0", "4", '"2"', "x", "", "+2", "03")
            lines.append("/codon_start=" + dice.pick(bad if rough and dice.chance(40) else good))
        elif kind == 9:
            body = synthetic.random_protein(dice.pick((1, 5, 20)), dice.below(1000))
            if dice.chance(50):
                lines.append(f'/translation="{body}"')
            else:
                lines += [f'/translation="{body}', body.lower(), body[:3] + ' x*"']
            if rough and dice.chance(15):
                lines.append(f'/translation="{body}"')
        elif kind == 10 and rough:
            lines.append(
                dice.pick(
                    (
                        '/translation=""', '/translation="M>K"', '/translation="M_?1"',
                        "/translation=MKL", '/translation="MéK 　L"',
                        '/translation="؀ MK"', "/transl_except=(pos:1..3,aa:Sec)",
                        '/exception="RNA editing"', "/ribosomal_slippage", "/trans_splicing",
                        '/artificial_location="x"',
                    )
                )
            )
        elif kind == 11 and rough:
            lines.append(
                dice.pick(
                    (
                        '/café="1"', '/café="2"', '/K="k"', '/K="k2"',
                        '/record identifier="RID"', '/CDS coordinates="CC"', '/x="1"́',
                    )
                )
            )
        else:
            lines.append(f'/db_xref="ExampleDB:{dice.below(1000)}"')
    return [INDENT + line for line in lines]


def _record(dice: Dice, index: int, rough: bool) -> list[str]:
    length = dice.pick((30, 60, 90, 150))
    if rough and dice.chance(15):
        length = dice.pick((0, 2, 9))
    dna = _dna(dice, length, rough)
    locus = dice.pick(("TEST", "REC", "EX_LOC001")) + str(index)
    declared = str(len(dna.encode("utf-8")))
    unit = "bp"
    if rough and dice.chance(12):
        declared = dice.pick((str(length + 1), "x", "0"))
    if rough and dice.chance(4):
        unit = "aa"
    lines = [f"{HEADER_KEY}       {locus} {declared} {unit} DNA circular"]
    if rough and dice.chance(5):
        lines = [dice.pick((HEADER_KEY, f"{HEADER_KEY} {locus}", f"{HEADER_KEY}\t{locus} 9 bp DNA"))]
    if dice.chance(70):
        lines.append("DEFINITION  " + dice.pick(("Test record.", "A long definition", "")))
        if dice.chance(40):
            lines.append("            continued here.")
    if dice.chance(70):
        lines.append("ACCESSION   " + dice.pick(("TEST001", "AB1 AB2", "", "X Y Z")))
    if dice.chance(30):
        lines += ["KEYWORDS    value", "            more"]
    if not (rough and dice.chance(8)):
        lines.append("FEATURES             Location/Qualifiers")
        keys = [dice.pick(("CDS", "CDS", "gene", "source")) for _ in range(dice.pick((1, 1, 2, 3)))]
        if "CDS" not in keys and not (rough and dice.chance(30)):
            keys.append("CDS")
        for key in keys:
            location = _location(dice, length, rough)
            if len(location) > 30 and dice.chance(50):
                cut = 5 + dice.below(len(location) - 6)
                lines += [f"     {key:<16}{location[:cut]}", INDENT + location[cut:]]
            else:
                lines.append(f"     {key:<16}{location}")
            lines += _qualifiers(dice, rough)
    if not (rough and dice.chance(10)):
        lines.append(SEQUENCE_KEY + dice.pick(("", "", "      ")))
        for start in range(0, len(dna), 60):
            chunk = dna[start : start + 60]
            groups = " ".join(chunk[at : at + 10] for at in range(0, len(chunk), 10))
            lines.append(f"{start + 1:>9} {groups}")
    if not (rough and dice.chance(8)):
        lines.append("//")
    if rough and dice.chance(5):
        lines.append(dice.pick(("", "  ", "stray text", " ")))
    return lines


def genbank_corpus(seed: int, count: int) -> list[Case]:
    """GenBank documents of one to three records: nested, fuzzy and wrapped locations,
    wrapped and escaped qualifiers, supplied and derived translations, ambiguity codes, and
    (in the rough half) the unsupported and malformed constructs that must fail."""
    dice = Dice(seed)
    protein_fields = (
        None, ("protein_id", "record identifier", "CDS coordinates"), ("product",), (),
        ("locus_tag", "gene"),
    )
    nucleotide_fields = (None, ("accession",), ("description", "record name", "accession"), ())
    corpus = []
    for _ in range(count):
        rough = dice.chance(45)
        lines = []
        for index in range(dice.pick((1, 1, 1, 2, 3))):
            lines += _record(dice, index, rough)
        ending = dice.pick(("\n", "\n", "\r\n"))
        text = ending.join(lines) + (ending if dice.chance(90) else "")
        if dice.chance(8):
            text = "﻿" + text
        molecule = PROTEIN if dice.chance(65) else NUCLEOTIDE
        fields = dice.pick(protein_fields if molecule is PROTEIN else nucleotide_fields)
        corpus.append(
            Case(text, molecule, fields=fields, delimiter=dice.pick((" | ", " / ", "")))
        )
    return corpus


def outcome(directory: Path, case: Case) -> dict:
    """Everything observable about one import, in a form that can be compared with the
    reference: the error text, or the canonical FASTA digest plus every index row."""
    try:
        if case.paste:
            dataset = import_input(
                PasteInput(case.text),
                case.molecule,
                Role.QUERY,
                case.template,
                directory / f"paste-{uuid.uuid4().hex}",
                Cancellation(),
            )
        else:
            dataset = import_files(
                directory, [(case.name, case.text)], case.molecule, case.template
            )
    except LocalError as exc:
        return {"error": exc.message}
    with SequenceReader(dataset) as reader:
        rows = []
        for info in reader.each():
            full = reader.info(info.id, metadata=True)
            rows.append(
                [full.id, full.ordinal, full.name, full.length, full.offset,
                 full.provenance.to_json()]
            )
    manifest = dataset.manifest
    return {
        "fasta": hashlib.sha256(dataset.fasta.read_bytes()).hexdigest(),
        "rows": rows,
        "sources": list(manifest.sources),
        "count": manifest.sequence_count,
        "total": manifest.total_length,
    }


def digest(value) -> str:
    """SHA-256 of a JSON-serializable value in a canonical encoding."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()
