"""GenBank flat-file reading for Local BLAST: whole nucleotide records or CDS proteins.

Ports ``reference GenBank.swift:3-407``. This is permissive sequence extraction for
search, not annotation checking. It deliberately shares no code with Biopython or with
Kannotate's GenBank reader: a supplied ``/translation`` is used unchanged (whitespace
removed, no location, genetic-code, length or biological check), and derivation runs only
when no translation is supplied. Byte lengths, not character counts, decide the ORIGIN
length check and CDS extraction. Character classes come from ``kblast.local.textrules``.
"""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .models import (
    PROTEIN_NAME_FIELDS,
    Cancellation,
    LocalError,
    Molecule,
    NameTemplate,
    Provenance,
)
from .textrules import (
    canonical_key,
    characters,
    has_prefix,
    has_suffix,
    parse_int,
    remove_whitespace,
    remove_whitespace_and_numbers,
    replace_character,
    split_at,
    split_character,
    split_whitespace,
    trim_whitespace,
)

# Genetic codes supported by derivation; any other needs a supplied translation.
SUPPORTED_TABLES = (1, 2, 4, 11)
# Qualifiers that make derivation unreliable (``reference GenBank.swift:227-234``).
DERIVATION_BLOCKERS = (
    "transl_except", "exception", "ribosomal_slippage", "trans_splicing", "artificial_location",
)

CODON_BASES = "TCAG"
# Standard code in ``CODON_BASES`` order, one row per first base.
STANDARD_RESIDUES = "".join(
    ("FFLLSSSSYY**CC*W", "LLLLPPPPHHQQRRRR", "IIIMTTTTNNKKSSRR", "VVVVAAAADDEEGGGG")
)
TABLE_CHANGES = {
    2: {"AGA": "*", "AGG": "*", "ATA": "M", "TGA": "W"},
    4: {"TGA": "W"},
}
START_CODONS = {
    1: frozenset(("TTG", "CTG", "ATG")),
    2: frozenset(("ATT", "ATC", "ATA", "ATG", "GTG")),
    4: frozenset(("TTA", "TTG", "CTG", "ATT", "ATC", "ATA", "ATG", "GTG")),
    11: frozenset(("TTG", "CTG", "ATT", "ATC", "ATA", "ATG", "GTG")),
}
# Readings of each IUPAC nucleotide symbol.
AMBIGUITY = {
    "A": "A", "C": "C", "G": "G", "T": "T", "R": "AG", "Y": "CT", "S": "CG", "W": "AT",
    "K": "GT", "M": "AC", "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT",
}
CODONS_PER_CANCEL_CHECK = 1024
_COMPLEMENTABLE = b"ACGTRYMKBDHVNSW"
_COMPLEMENT = bytes.maketrans(_COMPLEMENTABLE, b"TGCAYRKMVHDBNSW")
_DIGITS = re.compile(r"[0-9]+")


@dataclass
class Feature:
    """One feature-table entry. Qualifier values keep their order; a repeated qualifier has
    several values (``reference GenBank.swift:4-8``)."""

    key: str
    location: str
    qualifiers: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Record:
    """One LOCUS ... // record (``reference GenBank.swift:9-17``)."""

    locus: str = ""
    accession: str = ""
    definition: str = ""
    sequence: str = ""
    features: list[Feature] = field(default_factory=list)
    declared_length: int | None = None
    is_protein: bool = False


class _Scanner:
    """Line-by-line state of ``parse_genbank``. Only LOCUS resets the record; the qualifier
    and header-field state carry over exactly as in the reference."""

    def __init__(self, source: str, writer, template: NameTemplate, cancel: Cancellation):
        self.source, self.writer, self.template, self.cancel = source, writer, template, cancel
        self.record = Record()
        self.origin: list[str] = []  # ORIGIN lines of the open record, joined at its end
        self.feature: Feature | None = None
        self.names: dict[str, str] = {}  # canonical qualifier name -> spelling first seen
        self.in_origin = False
        self.in_features = False
        self.qualifier: str | None = None
        self.quoted = False
        self.fragments: list[str] = []
        self.last_field = ""
        self.open = False

    def quoted_fragment(self, text: str) -> tuple[str, bool]:
        """Text up to the closing quote and whether the value is still open. ``""`` is an
        escaped quote; anything after the closing quote is an error."""
        if '"' not in text:
            return text, True
        clusters = characters(text)
        result = []
        index, size = 0, len(clusters)
        while index < size:
            if clusters[index] == '"':
                if index + 1 < size and clusters[index + 1] == '"':
                    result.append('"')
                    index += 2
                    continue
                if index != size - 1:
                    raise LocalError(
                        f"Unexpected text after a quoted qualifier in record {self.record.locus}."
                    )
                return "".join(result), False
            result.append(clusters[index])
            index += 1
        return "".join(result), True

    def finish_qualifier(self) -> None:
        if self.qualifier is not None:
            if self.quoted:
                raise LocalError(
                    f"Record {self.record.locus} has an unterminated /{self.qualifier} qualifier."
                )
            if self.feature is not None:
                name = self.names.setdefault(canonical_key(self.qualifier), self.qualifier)
                self.feature.qualifiers.setdefault(name, []).append("".join(self.fragments))
        self.qualifier = None
        self.fragments.clear()

    def finish_feature(self) -> None:
        self.finish_qualifier()
        if self.feature is not None:
            self.record.features.append(self.feature)
        self.feature = None

    def consume(self, line: str) -> None:
        self.cancel.check()
        if has_prefix(line, "LOCUS "):
            if self.open:
                raise LocalError(f"Record {self.record.locus} is missing its // terminator.")
            self.record = Record()
            self.origin = []
            self.open = True
            self.in_origin = False
            self.in_features = False
            words = split_whitespace(line)
            if len(words) < 4:
                raise LocalError("Malformed LOCUS line.")
            self.record.locus = words[1]
            self.record.declared_length = parse_int(words[2])
            self.record.is_protein = words[3].lower() == "aa"
            return
        if not self.open:
            if trim_whitespace(line):
                raise LocalError("Expected a LOCUS line between GenBank records.")
            return
        if has_prefix(line, "//"):
            self.finish_feature()
            self.record.sequence = "".join(self.origin)
            self.origin = []
            try:
                emit_record(self.record, self.source, self.writer, self.template, self.cancel)
            except LocalError as exc:
                raise LocalError(
                    f"Record {self.record.locus}: {exc.message}", details=exc.details
                ) from exc
            self.open = False
            return
        if has_prefix(line, "ORIGIN"):
            self.finish_feature()
            self.in_origin = True
            self.in_features = False
            return
        if self.in_origin:
            self.origin.append(remove_whitespace_and_numbers(line))
            return
        if has_prefix(line, "FEATURES"):
            self.in_features = True
            return
        if self.in_features:
            self.feature_line(line)
            return
        field, text = split_at(line, 12)
        field, text = trim_whitespace(field), trim_whitespace(text)
        if field == "ACCESSION":
            words = split_character(text, " ", keep_empty=False)
            self.record.accession = words[0] if words else ""
        if field == "DEFINITION":
            self.record.definition = text
        if not field and self.last_field == "DEFINITION":
            self.record.definition += " " + text
        if field:
            self.last_field = field

    def feature_line(self, line: str) -> None:
        # The INSDC feature key occupies columns 6 to 20; location and qualifiers begin at 22.
        columns, text = split_at(line, 21)
        key = trim_whitespace(split_at(split_at(columns, 5)[1], 15)[0])
        text = trim_whitespace(text)
        if key:
            self.finish_feature()
            self.feature = Feature(key=key, location=text)
            self.names = {}
        elif self.quoted:
            fragment, self.quoted = self.quoted_fragment(text)
            self.fragments.append(("" if self.qualifier == "translation" else " ") + fragment)
        elif has_prefix(text, "/"):
            self.finish_qualifier()
            pieces = split_character(text[1:], "=", limit=1)
            self.qualifier = pieces[0]
            value = pieces[1] if len(pieces) > 1 else ""
            if has_prefix(value, '"'):
                value, self.quoted = self.quoted_fragment(value[1:])
            self.fragments.append(value)
        elif self.qualifier is None:
            if self.feature is not None:
                self.feature.location += text
        elif text:
            self.fragments.append(text)


def parse_genbank(
    lines: Iterator[str],
    first: str,
    source: str,
    writer,
    template: NameTemplate,
    cancel: Cancellation,
) -> None:
    """Read every record of one GenBank input and append its sequences to ``writer``
    (``reference GenBank.swift:18-157``).

    ``first`` is the first content line (it starts with ``LOCUS``); ``lines`` yields the
    rest. The state machine, column rules (feature key in columns 6 to 20, text from column
    22, header field in the first 12 columns), quoted-qualifier continuation (``""`` is an
    escaped quote; continuation lines join with a space except for ``translation``) and every
    structural error (missing ``//``, text between records, malformed LOCUS, unterminated or
    trailing-text qualifier) follow the reference line for line. ``declared_length`` is
    ``textrules.parse_int`` of the third LOCUS word; a record is protein when the fourth word
    lowercased is ``aa``. Errors raised while emitting a record are prefixed
    ``Record <locus>: ``. Cancellation is checked per line.
    """
    scanner = _Scanner(source, writer, template, cancel)
    scanner.consume(first)
    for line in lines:
        scanner.consume(line)
    if scanner.open:
        raise LocalError(f"Record {scanner.record.locus} is incomplete (missing //).")


def emit_record(
    record: Record, source: str, writer, template: NameTemplate, cancel: Cancellation
) -> None:
    """Append one record's sequences (``reference GenBank.swift:158-222``).

    GenPept (amino-acid) records are refused. For a nucleotide writer the whole ORIGIN
    sequence is one record whose UTF-8 byte length must equal the declared length, named by
    the template over ``record name``, ``record identifier``, ``accession`` and
    ``description`` with the locus as fallback. For a protein writer every CDS, in order,
    becomes one sequence: the single supplied ``/translation`` with whitespace removed and
    ``trust_translation=True``, else ``derive``; named by the template over the record fields
    plus the first value of each protein name qualifier and ``CDS coordinates``, with fallback
    ``<locus>:CDS<n>:<location>``. A record without CDS features fails. Errors inside one CDS
    are prefixed ``CDS <locus_tag, protein_id or location>: ``.
    """
    if record.is_protein:
        raise LocalError(
            "GenPept amino-acid records are outside the supported GenBank nucleotide/CDS "
            "format. Use protein FASTA."
        )
    fields = {
        "record name": record.locus,
        "record identifier": record.accession or record.locus,
        "accession": record.accession,
        "description": record.definition,
    }
    if writer.molecule is Molecule.NUCLEOTIDE:
        declared = record.declared_length
        if declared is not None and declared != _byte_length(record.sequence):
            raise LocalError(
                "ORIGIN length does not match LOCUS. Supply a complete nucleotide record."
            )
        writer.append(
            template.resolve(fields, fallback=record.locus),
            record.sequence,
            Provenance(source=source, record=record.locus, record_fields=fields),
        )
        return
    coding = [feature for feature in record.features if feature.key == "CDS"]
    if not coding:
        raise LocalError(
            "There are no CDS features. Choose whole-record nucleotide input or provide "
            "protein FASTA."
        )
    prepared: list[bytes] = []

    def nucleotides() -> bytes:
        # One uppercase copy serves every CDS of the record that needs derivation.
        if not prepared:
            prepared.append(_prepare(record.sequence))
        return prepared[0]

    for ordinal, feature in enumerate(coding, start=1):
        cancel.check()
        qualifiers = feature.qualifiers
        identifier = (
            qualifiers.get("locus_tag") or qualifiers.get("protein_id") or [feature.location]
        )[0]
        try:
            supplied = qualifiers.get("translation")
            notes = None
            if supplied is not None:
                if len(supplied) != 1:
                    raise LocalError(
                        "Multiple /translation qualifiers are ambiguous. Provide one supplied "
                        "translation."
                    )
                # Deliberately no location, genetic-code, length or biological check here.
                sequence = remove_whitespace(supplied[0])
            else:
                sequence, notes = derive(record.sequence, feature, cancel, prepared=nucleotides)
            names = dict(fields)
            for key in PROTEIN_NAME_FIELDS:
                values = qualifiers.get(key)
                if values:
                    names[key] = values[0]
            names["CDS coordinates"] = feature.location
            fallback = f"{record.locus}:CDS{ordinal}:{feature.location}"
            writer.append(
                template.resolve(names, fallback=fallback),
                sequence,
                Provenance(
                    source=source,
                    record=record.locus,
                    location=feature.location,
                    qualifiers={key: list(values) for key, values in qualifiers.items()},
                    record_fields=fields,
                    supplied_translation=supplied is not None,
                    processing_notes=notes,
                ),
                trust_translation=supplied is not None,
            )
        except LocalError as exc:
            raise LocalError(f"CDS {identifier}: {exc.message}", details=exc.details) from exc


def _byte_length(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def _prepare(dna: str) -> bytes:
    """Uppercase, U-to-T converted bytes of an ORIGIN sequence. Coordinates count bytes."""
    return replace_character(dna.upper(), "U", "T").encode("utf-8")


@dataclass(frozen=True)
class Location:
    """A parsed CDS location (``reference GenBank.swift:271-343``).

    ``kind`` is ``range``, ``join`` or ``complement``. A range holds 1-based inclusive
    ``start`` and ``end`` (a single position has both equal) and whether each end is fuzzy
    (``<``/``>``); a join holds two or more ``parts``; a complement holds one part.
    """

    kind: str
    start: int = 0
    end: int = 0
    start_partial: bool = False
    end_partial: bool = False
    parts: tuple[Location, ...] = ()

    @classmethod
    def parse(cls, raw: str) -> Location:
        """Parse after removing whitespace. Supports ``a..b``, single positions, ``<``/``>``
        ends, nested ``join(...)`` (at least two parts) and ``complement(...)``. Endpoints are
        positive ASCII-digit integers with ``start <= end``. Everything else (remote, order,
        between-base, uncertain positions) raises the reference's unsupported-location
        error."""
        pending: list[str | _LocationGroup] = [raw]
        parsed: list[Location] = []
        while pending:
            item = pending.pop()
            if isinstance(item, _LocationGroup):
                if item.error is not None:
                    raise _unsupported(item.error)
                children = tuple(parsed[-item.count:])
                del parsed[-item.count:]
                parsed.append(cls(item.kind, parts=children))
                continue
            text = remove_whitespace(item)
            if has_prefix(text, "complement(") and has_suffix(text, ")"):
                pending.extend((_LocationGroup("complement", 1), text[11:-1]))
            elif has_prefix(text, "join(") and has_suffix(text, ")"):
                parts, balanced = _join_parts(text[5:-1])
                # Diagnose the first invalid child before an invalid enclosing join.
                error = None if balanced and len(parts) >= 2 else item
                pending.append(_LocationGroup("join", len(parts), error))
                pending.extend(reversed(parts))
            else:
                ends = text.split("..")
                if len(ends) > 2:
                    raise _unsupported(item)
                start, start_partial = _endpoint(ends[0], item)
                end, end_partial = _endpoint(ends[-1], item)
                if start > end:
                    raise _unsupported(item)
                parsed.append(cls("range", start, end, start_partial, end_partial))
        return parsed[0]

    @property
    def partial(self) -> tuple[bool, bool]:
        """Fuzziness of the two outer ends, in translation direction."""
        def endpoint(at_start: bool) -> bool:
            node = self
            while node.kind != "range":
                if node.kind == "complement":
                    at_start = not at_start
                node = node.parts[0 if at_start else -1]
            return node.start_partial if at_start else node.end_partial
        return endpoint(True), endpoint(False)

    def extract(self, sequence: bytes) -> bytes:
        """Evaluate ranges and groups in source order. Coordinates index uppercase DNA bytes."""
        pending = [(self, False)]
        values: list[bytes] = []
        while pending:
            node, children_ready = pending.pop()
            if node.kind == "range":
                if node.end > len(sequence):
                    raise LocalError("CDS coordinates exceed the available ORIGIN sequence.")
                bases = sequence[node.start - 1:node.end]
                if bases.translate(None, _COMPLEMENTABLE):
                    raise LocalError("Invalid nucleotide in CDS.")
                values.append(bases)
            elif not children_ready:
                pending.append((node, True))
                pending.extend((child, False) for child in reversed(node.parts))
            elif node.kind == "complement":
                values.append(values.pop()[::-1].translate(_COMPLEMENT))
            else:
                first = len(values) - len(node.parts)
                joined = b"".join(values[first:])
                del values[first:]
                values.append(joined)
        return values[0]


@dataclass(frozen=True)
class _LocationGroup:
    """A constructor waiting for its child expressions to be parsed."""
    kind: str
    count: int
    error: str | None = None


def _join_parts(inside: str) -> tuple[list[str], bool]:
    """Split at commas outside nested parentheses, respecting grapheme delimiters."""
    parts = []
    start = offset = depth = 0
    for cluster in inside if inside.isascii() else characters(inside):
        if cluster == "," and depth == 0:
            parts.append(inside[start:offset])
            start = offset + 1
        elif cluster == "(":
            depth += 1
        elif cluster == ")":
            depth -= 1
        offset += len(cluster)
    parts.append(inside[start:])
    return parts, depth == 0


def _unsupported(raw: str) -> LocalError:
    return LocalError(
        f"Unsupported CDS location {raw}. Derivation supports local ranges, join and "
        "complement; supply /translation for other locations."
    )


def _endpoint(text: str, raw: str) -> tuple[int, bool]:
    partial = has_prefix(text, "<") or has_prefix(text, ">")
    digits = text[1:] if partial else text
    position = parse_int(digits) if _DIGITS.fullmatch(digits) else None
    if position is None or position <= 0:
        raise _unsupported(raw)
    return position, partial


def derive(
    dna: str,
    feature: Feature,
    cancel: Cancellation,
    *,
    prepared: Callable[[], bytes] | None = None,
) -> tuple[str, list[str]]:
    """Protein and processing notes for a CDS without ``/translation``
    (``reference GenBank.swift:223-268``).

    Fails for any ``DERIVATION_BLOCKERS`` qualifier, an empty ORIGIN, a genetic code outside
    ``SUPPORTED_TABLES`` (default 1), a ``codon_start`` outside 1 to 3 (default 1), a repeated
    ``transl_table`` or ``codon_start``, a CDS shorter than ``codon_start`` and a CDS without
    one complete codon. The first note states the code/offset policy; a second note reports 1
    or 2 discarded trailing nucleotides.

    ``prepared`` may supply the uppercase, U-to-T converted bytes of ``dna`` so that a record
    with many CDS features converts its sequence once.
    """
    qualifiers = feature.qualifiers
    for key in DERIVATION_BLOCKERS:
        if key in qualifiers:
            raise LocalError(
                f"No supplied translation and /{key} prevents reliable derivation. Supply an "
                "annotated /translation or protein FASTA."
            )
    if not dna:
        raise LocalError(
            "No supplied translation or ORIGIN sequence. Supply a complete record or protein "
            "FASTA."
        )
    code = qualifiers.get("transl_table", ["1"])[0]
    table = parse_int(code)
    if table not in SUPPORTED_TABLES:
        raise LocalError(
            f"Unsupported genetic code {code}. Derivation supports tables 1, 2, 4 and 11; "
            "supply /translation for other codes."
        )
    offset = parse_int(qualifiers.get("codon_start", ["1"])[0])
    if offset is None or not 1 <= offset <= 3:
        raise LocalError("Invalid /codon_start; expected 1, 2 or 3.")
    for key in ("transl_table", "codon_start"):
        if len(qualifiers.get(key, ())) > 1:
            raise LocalError(f"Ambiguous repeated /{key} qualifier.")
    location = Location.parse(feature.location)
    bases = location.extract(_prepare(dna) if prepared is None else prepared())
    if len(bases) < offset:
        raise LocalError("CDS is shorter than /codon_start.")
    bases = bases[offset - 1 :]
    protein = translate(bases, table, not location.partial[0] and offset == 1, cancel)
    if not protein:
        raise LocalError("CDS does not encode a complete amino acid.")
    notes = [
        f"Derived complete codons using genetic code {table}, codon_start {offset}. "
        "Recognized complete starts become M; other starts translate normally. Unresolved "
        "ambiguous codons become X; internal stops are retained and one terminal stop is "
        "omitted."
    ]
    if len(bases) % 3:
        notes.append(f"Discarded {len(bases) % 3} incomplete trailing CDS nucleotides.")
    return protein, notes


# Per table: codon bytes -> (residue or X, every reading is a start codon). Filled on demand;
# at most 15 ** 3 entries each.
_CODONS: dict[int, dict[bytes, tuple[str, bool]]] = {}


def _reading(codon: bytes, table: int) -> tuple[str, bool]:
    try:
        first, second, third = (AMBIGUITY[chr(base)] for base in codon)
    except KeyError:
        raise LocalError("Invalid nucleotide in CDS.") from None
    changes = TABLE_CHANGES.get(table, {})
    starts = START_CODONS.get(table, START_CODONS[1])
    residues = set()
    start = True
    for a in first:
        for b in second:
            for c in third:
                triplet = a + b + c
                index = CODON_BASES.index(a) * 16 + CODON_BASES.index(b) * 4 + CODON_BASES.index(c)
                residues.add(changes.get(triplet, STANDARD_RESIDUES[index]))
                start = start and triplet in starts
    return (residues.pop() if len(residues) == 1 else "X"), start


def translate(
    bases: bytes, table: int, complete_start: bool, cancel: Cancellation | None = None
) -> str:
    """Translate complete codons (``reference GenBank.swift:345-406``).

    Standard code with the reference's table 2 and 4 changes. IUPAC ambiguity is expanded:
    a codon whose every reading gives one residue yields it, otherwise ``X``. When
    ``complete_start`` and every reading of the first codon is a start codon of the table, the
    first residue is ``M``. Internal stops stay as ``*``; one terminal ``*`` is removed.
    Cancellation is checked every 1,024 codons.
    """
    bases = bytes(bases)
    codons = _CODONS.setdefault(table, {})
    size = len(bases) - len(bases) % 3
    step = 3 * CODONS_PER_CANCEL_CHECK
    residues = []
    for block in range(0, size, step):
        if cancel is not None:
            cancel.check()
        for index in range(block, min(block + step, size), 3):
            codon = bases[index : index + 3]
            reading = codons.get(codon)
            if reading is None:
                reading = codons[codon] = _reading(codon, table)
            residues.append(reading[0])
    if size and complete_start and codons[bases[:3]][1]:
        residues[0] = "M"
    protein = "".join(residues)
    return protein[:-1] if protein.endswith("*") else protein
