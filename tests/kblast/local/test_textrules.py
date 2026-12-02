"""Scalar and grapheme semantics used by the two parsers."""

import pytest

from kblast.local import textrules as rules

from .parser_support import digest, text_corpus


def test_foundation_and_character_whitespace_are_distinct():
    for c in ("\u001c", "\u001d", "\u001e", "\u001f", "\ufeff"):
        assert not rules.is_whitespace(c)
        assert not rules.is_foundation_whitespace_or_newline(c)
        assert rules.trim_whitespace_and_newlines(c + "x" + c) == c + "x" + c
    assert rules.is_foundation_whitespace("\u200b")
    assert not rules.is_whitespace("\u200b")
    for c in ("\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029"):
        assert rules.is_whitespace(c) and rules.is_newline(c)
        assert not rules.is_foundation_whitespace(c) and rules.is_foundation_whitespace_or_newline(
            c
        )
    assert rules.trim_whitespace("\u200b X\t") == "X"
    assert rules.drop_leading_whitespace(" \u0301\u200bA") == "\u200bA"
    assert rules.remove_whitespace_and_numbers("1\u0301A½四２ \u0301U") == "AU"
    assert rules.is_number("\U00011de0") and not rules.is_number("M")
    assert rules.remove_whitespace("B\u0301 \u0301A") == "B\u0301A"


def test_grapheme_delimiters_and_canonical_equivalence():
    assert not rules.has_prefix(">\u0301foo", ">")
    assert rules.has_prefix("\u037ecomment", ";")
    assert rules.find_character("x>\u0301y\u0600>q>z", ">") == 7
    assert rules.find_character("\u037eabc", ";") == 0
    assert rules.canonical_key("e\u0301") == rules.canonical_key("é")
    assert rules.split_character("a=\u0301b=c", "=", limit=1) == ["a=\u0301b", "c"]
    assert rules.characters("a\u0301\r\n\u1100\u1161👋🏽") == [
        "a\u0301",
        "\r\n",
        "\u1100\u1161",
        "👋🏽",
    ]
    assert rules.split_at("a\u0301b", 1) == ("a\u0301", "b")
    assert rules.find_character("a\r\nb", "\n") == -1
    assert not rules.has_prefix("\r\n", "\r") and not rules.has_suffix("\r\n", "\n")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("+00011", 11),
        ("-0", 0),
        (str(-(1 << 63)), -(1 << 63)),
        (str((1 << 63) - 1), (1 << 63) - 1),
        (str(1 << 63), None),
        (str(-(1 << 63) - 1), None),
        (" 1", None),
        ("3_0", None),
        ("١", None),
        ("−1", None),
        ("1\0", None),
        ("-", None),
        ("1.0", None),
        ("0" * 5000 + "11", 11),
        ("9" * 5000, None),
    ],
    ids=lambda value: "long-number" if isinstance(value, str) and len(value) > 50 else None,
)
def test_parse_signed_machine_int(value, expected):
    assert rules.parse_int(value) == expected


def test_debug_quotes_match_error_messages():
    assert rules.debug_description("\x1c") == '"\\u{1C}"'
    assert rules.debug_description("\u0301") == '"\\u{0301}"'
    assert rules.debug_description("\u0600") == '"\\u{0600}"'
    assert rules.debug_description("\0") == '"\\0"'
    assert rules.debug_description("🙂") == '"🙂"'


def test_seeded_unicode_text_reference_digest():
    # Each entry includes scalar spellings of the output so normalization cannot hide a change.
    def points(text):
        return list(map(ord, text))

    def observe(s):
        number = rules.parse_int(s)
        return (
            points(rules.debug_description(s)),
            points(rules.drop_leading_whitespace(s)),
            list(map(points, rules.split_whitespace(s))),
            points(rules.remove_whitespace(s)),
            points(rules.remove_whitespace_and_numbers(s)),
            points(rules.trim_whitespace(s)),
            points(rules.trim_whitespace_and_newlines(s)),
            rules.has_prefix(s, ">"),
            rules.has_prefix(s, ";"),
            rules.find_character(s, ">"),
            "nil" if number is None else str(number),
            list(map(points, rules.characters(s))),
            list(map(points, rules.split_character(s, "=", limit=1))),
            list(map(points, rules.split_character(s, " ", keep_empty=False))),
        )

    inputs = (s.removeprefix("\ufeff") for s in text_corpus(731, 96))
    assert digest([observe(s) for s in inputs]) == (
        "41edc50b77bdb231ef712ffadb3abe06e9a02ec2aac1f3d9cdb7e59bda5f5de1"
    )
