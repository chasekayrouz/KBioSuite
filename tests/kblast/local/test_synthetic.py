"""The seeded generator must reproduce the reference tests' sequences exactly.

Digests and edge residues below were printed by the reference generator itself (compiled
from ``reference tests IntegrationTests.swift:6-29`` with Swift 6.4 on 2026-11-25), so
they verify the port against real reference output, not against a re-derivation.
"""

import hashlib

import pytest

from . import synthetic


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@pytest.mark.parametrize(
    ("count", "seed", "expected", "head", "tail"),
    [
        (179, 17, "07fbd66ca66e5b0cfed78177552411eff82e07035c0ae9c98f06fb76b4dd1bf8",
         "CEADMSRKANSA", "KVRYYE"),
        (1, 0, "8c2574892063f995fdf756bce07f46c1a5193e54cd52837ed91e32008ccf41ac", "R", "R"),
        (5, 1, "bcc894538e71ea6ea3993334593aa2fcfceec3ab1772cd2559ac2caf2b2f9b69",
         "KIQCK", "KIQCK"),
        (40, 2, "28ede333fb79bf9f6e22746ece948a27413835c49cf5f099d50f706ae6139ea8",
         "CGPKNWVTNFHG", "YWSLQK"),
        (300, 99, "b6d1693e247f0aff04c427865f939b5c40a13f75c122f4243cac4e90fff5fd9a",
         "IPGSLVHAFCTP", "QHKNQM"),
        (1000, 12345, "ea0517845b4675fa6528f048dc319ad92f6f05225b2979271ba438dbb8fa491d",
         "LHGDAAHLVIWS", "YQKYIC"),
        # The largest seed exercises 64-bit wraparound of the multiplication.
        (64, 2**64 - 1, "eeaba281244b66126ae741a64b1d9ca4e81da17f6a855209ff96531b9c46ea98",
         "VISGKRNSCFHF", "ESHQWA"),
    ],
)
def test_random_protein_matches_reference_output(count, seed, expected, head, tail):
    protein = synthetic.random_protein(count, seed)
    assert len(protein) == count
    assert set(protein) <= set(synthetic.ALPHABET)
    assert (protein[:12], protein[-6:]) == (head, tail)
    assert digest(protein) == expected


def test_fixture_sequences_match_reference_output():
    protein, dna = synthetic.fixture_protein(), synthetic.fixture_dna()
    assert (len(protein), protein[0], len(dna), dna[0]) == (180, "M", 541, "A")
    assert digest(protein) == "0f89c2978d0e01ece198749e292382c1a06a59b6ca69c24dfc87aecd6e53ca6f"
    assert digest(dna) == "bb69577c4df2494821eb5e4fa53b3a0cdb8b53b7d71e85744c9a1b9f37af1f80"
    assert digest(synthetic.reverse(dna)) == (
        "b206ce6d801e036ce2d799f32dc4a64be33e12dc2109a9c1d0ef3dbf14654113"
    )


def test_generator_is_deterministic_and_seed_sensitive():
    assert synthetic.random_protein(50, 7) == synthetic.random_protein(50, 7)
    assert synthetic.random_protein(50, 7) != synthetic.random_protein(50, 8)
    assert synthetic.random_protein(0, 7) == ""
    # A longer draw extends a shorter one from the same seed.
    assert synthetic.random_protein(50, 7).startswith(synthetic.random_protein(20, 7))
    assert synthetic.random_protein(5, 2**64 + 3) == synthetic.random_protein(5, 3)


def test_coding_and_reverse_complement_are_consistent():
    assert sorted(synthetic.CODONS) == sorted(synthetic.ALPHABET)
    assert len(set(synthetic.CODONS.values())) == 20
    protein = synthetic.random_protein(30, 3)
    dna = synthetic.coding(protein)
    assert len(dna) == 90 and set(dna) <= set("ACGT")
    assert [dna[i : i + 3] for i in range(0, 90, 3)] == [synthetic.CODONS[r] for r in protein]
    assert synthetic.reverse(synthetic.reverse(dna)) == dna
    assert synthetic.reverse("AACG") == "CGTT"
    assert synthetic.repeat("P", 90) == "P" * 90
