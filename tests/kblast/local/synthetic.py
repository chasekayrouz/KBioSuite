"""Seeded synthetic sequences for Local BLAST tests.

A port of the reference tests' generator (``reference tests IntegrationTests.swift:6-29``)
that yields the same sequences for the same seeds, so expectations recorded from the
reference stay valid. Sequences exist only at run time; no residue run is committed.

Algorithm of ``random_protein(count, seed)``: a 64-bit linear congruential generator.
Starting from ``state = seed``, each residue first advances
``state = (state * 6364136223846793005 + 1442695040888963407) mod 2**64`` and then takes
``ALPHABET[(state >> 32) mod 20]``.
"""

ALPHABET = "ACDEFGHIKLMNPQRSTVWY"
MULTIPLIER = 6_364_136_223_846_793_005
INCREMENT = 1_442_695_040_888_963_407
MASK = (1 << 64) - 1
# One fixed codon per residue, so ``coding`` is reversible by translation.
CODONS = {
    "A": "GCT", "C": "TGT", "D": "GAT", "E": "GAA", "F": "TTT", "G": "GGT", "H": "CAT",
    "I": "ATT", "K": "AAA", "L": "CTG", "M": "ATG", "N": "AAT", "P": "CCT", "Q": "CAA",
    "R": "CGT", "S": "TCT", "T": "ACT", "V": "GTT", "W": "TGG", "Y": "TAT",
}
COMPLEMENT = {"A": "T", "T": "A", "C": "G", "G": "C"}


def random_protein(count: int, seed: int) -> str:
    """``count`` pseudo-random residues from the 20 standard amino acids."""
    state = seed & MASK
    residues = []
    for _ in range(count):
        state = (state * MULTIPLIER + INCREMENT) & MASK
        residues.append(ALPHABET[(state >> 32) % len(ALPHABET)])
    return "".join(residues)


def coding(protein: str) -> str:
    """A nucleotide sequence that translates to ``protein`` (no stop codon)."""
    return "".join(CODONS[residue] for residue in protein)


def reverse(dna: str) -> str:
    """Reverse complement of an unambiguous DNA sequence."""
    return "".join(COMPLEMENT[base] for base in reversed(dna))


def fixture_protein() -> str:
    """The 180-residue protein the reference integration tests search with."""
    return "M" + random_protein(179, 17)


def fixture_dna() -> str:
    """Its coding sequence behind one leading base, so the protein is in frame 2."""
    return "A" + coding(fixture_protein())


def repeat(symbol: str, count: int) -> str:
    """Generate a homopolymer of the specified length."""
    return symbol * count
