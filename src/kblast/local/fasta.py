"""FASTA and raw-sequence normalization.

Ports ``reference Sequences.swift:3-51`` (alphabets and the one-record accumulator)
and ``reference Sequences.swift:245-299`` (the record loop with header-boundary
recovery). Truncation of a protein record at its first incompatible symbol is deliberate and
recorded in provenance; it is never repaired, and a nucleotide record fails instead.

All character classes come from ``kblast.local.textrules``; none of Python's ``str`` class
methods (``isspace``, ``isdigit``, ``strip``, ``upper`` on non-ASCII) may decide a rule here.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

from .models import Cancellation, LocalError, Molecule, Provenance
from .textrules import (
    debug_description,
    drop_leading_whitespace,
    find_character,
    has_prefix,
    is_foundation_whitespace_or_newline,
    split_whitespace,
    trim_whitespace,
)

# Uppercase symbols kept in canonical sequences. Lowercase ASCII input is uppercased first.
NUCLEOTIDE_ALPHABET = frozenset("ACGTURYSWKMBDHVN")
PROTEIN_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ*")
RAW_RECORD_NAME = "unnamed"

# Byte tables of the ASCII fast path. A line of protein FASTA is ASCII almost always, and
# for ASCII text every rule below is a byte deletion or a byte search.
_ASCII_WHITESPACE = "\t\n\x0b\x0c\r "  # ASCII members of both white-space classes
_SPACE_BYTES = _ASCII_WHITESPACE.encode("ascii")
_FORMATTING_BYTES = b"-.0123456789"
_ALPHABETS = {
    Molecule.NUCLEOTIDE: NUCLEOTIDE_ALPHABET,
    Molecule.PROTEIN: PROTEIN_ALPHABET,
}
_ALPHABET_BYTES = {
    molecule: "".join(sorted(symbols | {s.lower() for s in symbols})).encode("ascii")
    for molecule, symbols in _ALPHABETS.items()
}


def accepts(symbol: str, molecule: Molecule) -> bool:
    """True when the ASCII ``symbol`` (either case) belongs to the molecule's alphabet
    (``reference Sequences.swift:6-9``). Non-ASCII symbols are never accepted."""
    if len(symbol) != 1:
        return False
    if "a" <= symbol <= "z":
        symbol = chr(ord(symbol) - 32)
    return symbol in _ALPHABETS[molecule]


def first_incompatible(sequence: str, molecule: Molecule) -> int:
    """Index of the first code point that is not in the molecule's alphabet (either case),
    or -1 (``reference Sequences.swift:78-81``)."""
    if sequence.isascii():
        rest = sequence.encode("ascii").translate(None, _ALPHABET_BYTES[molecule])
        return sequence.index(chr(rest[0])) if rest else -1
    return next(
        (index for index, symbol in enumerate(sequence) if not accepts(symbol, molecule)), -1
    )


@dataclass
class FastaSequence:
    """Working sequence of one record (``reference Sequences.swift:13-51``).

    ``append`` walks the text per code point: Foundation whitespace and newlines are skipped;
    after an incompatible symbol every further non-whitespace code point only increments
    ``discarded``; an accepted ASCII symbol is appended uppercased; ``-`` and ``.`` count as
    ``gaps``; ASCII digits 0 to 9 count as ``digits``; anything else becomes ``incompatible``
    (its ``textrules.debug_description``) with ``discarded = 1``.

    ``notes`` returns, in this order and only when applicable: the gap count sentence, the
    digit count sentence, the recovered-header sentence and the truncation sentence (symbol,
    1-based position ``len(residues) + 1`` and discarded count); ``None`` when there is none.
    The exact sentences are those of the reference.
    """

    residues: bytearray = field(default_factory=bytearray)
    gaps: int = 0
    digits: int = 0
    boundary_recovered: bool = False
    incompatible: str | None = None
    discarded: int = 0

    def append(self, text: str, molecule: Molecule) -> None:
        if not text.isascii():
            self._append_scalars(text, molecule)
            return
        data = text.encode("ascii").translate(None, _SPACE_BYTES)
        if not data:
            return
        if self.incompatible is not None:
            self.discarded += len(data)
            return
        rest = data.translate(None, _ALPHABET_BYTES[molecule])
        if not rest:
            self.residues += data.upper()
            return
        junk = rest.translate(None, _FORMATTING_BYTES)
        if junk:
            # The first byte that is neither a residue nor formatting ends the record.
            cut = data.index(junk[:1])
            self.incompatible = debug_description(chr(junk[0]))
            self.discarded = len(data) - cut
            data = data[:cut]
            rest = data.translate(None, _ALPHABET_BYTES[molecule])
        gaps = rest.count(b"-") + rest.count(b".")
        self.gaps += gaps
        self.digits += len(rest) - gaps
        self.residues += data.translate(None, _FORMATTING_BYTES).upper()

    def _append_scalars(self, text: str, molecule: Molecule) -> None:
        for scalar in text:
            if is_foundation_whitespace_or_newline(scalar):
                continue
            if self.incompatible is not None:
                self.discarded += 1
            elif scalar < "\x80" and accepts(scalar, molecule):
                self.residues += scalar.upper().encode("ascii")
            elif scalar in "-.":
                self.gaps += 1
            elif "0" <= scalar <= "9":
                self.digits += 1
            else:
                self.incompatible = debug_description(scalar)
                self.discarded = 1

    @property
    def notes(self) -> list[str] | None:
        result = []
        if self.gaps > 0:
            result.append(f"Removed {self.gaps} alignment gap characters (- or .).")
        if self.digits > 0:
            result.append(f"Removed {self.digits} numeric formatting characters.")
        if self.boundary_recovered:
            result.append("Recovered FASTA header without a preceding newline.")
        if self.incompatible is not None:
            result.append(
                f"Truncated at incompatible symbol {self.incompatible}, sequence position "
                f"{len(self.residues) + 1}; discarded {self.discarded} non-whitespace "
                "characters through the end of this record."
            )
        return result or None


def parse_fasta(
    lines: Iterator[str],
    first: str,
    source: str,
    allow_raw: bool,
    writer,
    cancel: Cancellation,
) -> None:
    """Append every record of one FASTA or raw input to ``writer``
    (``reference Sequences.swift:245-299``).

    ``first`` is the first content line (BOM and leading whitespace already removed, not a
    ``;`` comment); ``lines`` yields the remaining lines without their terminators. ``writer``
    is a ``sequences.SequenceWriter``; its ``molecule`` selects the alphabet.

    - Without a leading ``>`` the input is raw: allowed only when ``allow_raw`` (paste), named
      ``unnamed``, and a later ``>`` is an error (raw text and headers cannot be mixed).
    - Each later line has leading whitespace dropped; full-line ``;`` comments are skipped; a
      ``>`` anywhere on a line ends the current record there and starts the next header
      (``boundary_recovered`` when it is not the first character).
    - Flushing a record fails for an empty header (after ``trim_whitespace``), for any
      incompatible symbol in a nucleotide record, and for a record with no usable residue.
      Otherwise the complete header is the display name and provenance records the source,
      the header's first whitespace-delimited token as ``record``, the full header as
      ``original_header`` and the processing notes.

    Raises ``LocalError`` with the reference's messages and ``Cancelled`` (checked per line).
    """
    cancel.check()
    raw = not has_prefix(first, ">")
    if raw and not allow_raw:
        raise LocalError(
            "Expected a FASTA header (>) or a GenBank LOCUS record. Use Paste for a raw sequence."
        )
    molecule: Molecule = writer.molecule
    name = RAW_RECORD_NAME if raw else first[1:]
    sequence = FastaSequence()
    if raw:
        sequence.append(first, molecule)

    def flush() -> None:
        cancel.check()
        if not trim_whitespace(name):
            raise LocalError("A FASTA header is empty. Give the record a name.")
        if molecule is Molecule.NUCLEOTIDE and sequence.incompatible is not None:
            raise LocalError(
                f"Record {name}: incompatible symbol {sequence.incompatible} near sequence "
                f"position {len(sequence.residues) + 1} for selected nucleotide type. This may "
                "be protein input; check the selected type and source sequence."
            )
        if not sequence.residues:
            detail = (
                ""
                if sequence.incompatible is None
                else f" before incompatible symbol {sequence.incompatible} at sequence position 1"
            )
            raise LocalError(
                f"Record {name}: no usable {molecule.value} sequence{detail}. Check the "
                "selected type and source sequence."
            )
        words = split_whitespace(name)
        writer.append(
            name,
            sequence.residues.decode("ascii"),
            Provenance(
                source=source,
                record=words[0] if words else name,
                original_header=name,
                processing_notes=sequence.notes,
            ),
        )

    for line in lines:
        cancel.check()
        if line.isascii():
            content = line.lstrip(_ASCII_WHITESPACE)
            if content.startswith(";"):
                continue
            boundary = content.find(">")
        else:
            content = drop_leading_whitespace(line)
            if has_prefix(content, ";"):
                continue
            boundary = find_character(content, ">")
        if boundary < 0:
            sequence.append(content, molecule)
            continue
        # A delimiter on a sequence line starts the next record, including files
        # concatenated without a final newline. Its header is never read as residues.
        if raw:
            raise LocalError(
                "Raw sequence and FASTA headers cannot be mixed. Add a header to every record."
            )
        if boundary:
            sequence.append(content[:boundary], molecule)
        flush()
        name = content[boundary + 1 :]
        sequence = FastaSequence(boundary_recovered=boundary != 0)
    flush()
