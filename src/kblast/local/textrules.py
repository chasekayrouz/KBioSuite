"""Text predicates that reproduce the reference implementation's string behavior.

The reference is written in Swift; its whitespace, digit and newline classes differ from
Python's (``str.isspace`` also accepts U+001C to U+001F, ``str.strip`` uses that class,
``int`` and ``float`` accept digits, padding and underscores that Swift refuses). A parser
that uses the Python built-ins truncates, trims or rejects at different places, so every
FASTA and GenBank rule goes through this module. The code point sets below were read from the
reference runtime (Swift 6.4, macOS 27) on 2026-11-25 and are data, not approximations.

Used by the ports of ``reference Sequences.swift:20-39,74,174-175,258,276-285``,
``reference GenBank.swift:77,85,108,118-119,145-146,200,276,304``,
``reference Storage.swift:181-184,262-263,317-318`` and
``reference Results.swift:105-110``.

Two properties of Swift strings matter beyond the sets, and both affect only text that
holds non-ASCII characters:

1. ``Character`` operations work on extended grapheme clusters and classify a cluster by
   its first code point. A base character followed by combining marks is one cluster, so
   ``drop_leading_whitespace``, ``split_whitespace``, ``remove_whitespace`` and
   ``remove_whitespace_and_numbers`` consume or keep the whole cluster, and a ``>``, ``;``,
   ``=``, ``/`` or ``"`` that is followed by a combining mark is not that delimiter.
   CR LF is one cluster (a newline and whitespace). The newline characters, the C0/C1
   controls and NUL never join a neighbor.
2. String equality, ``hasPrefix`` and dictionary keys use canonical equivalence: U+037E
   equals ``;`` and U+212A equals ``K``.

``unicodedata`` exposes neither cluster boundaries nor these equivalences directly, so
clusters are computed here from the rules of Unicode Standard Annex 29 that can involve an
ASCII character or a white-space character: CR LF, controls, prepended marks, trailing
marks (extending and spacing marks and U+200D), Hangul syllable sequences and pairs of
regional indicators. The classes are ``unicodedata`` categories corrected by the tables
below, which were read from the same reference runtime. Two rules are left out: an emoji
joined to the next emoji by U+200D, and an Indic consonant joined to the next consonant by
a virama, each count as two clusters here and one in the reference. Neither can contain a
delimiter or white space, so the only effect is on the fixed columns of a GenBank line
(feature key in columns 6 to 20, header field in columns 1 to 12) when such a sequence lies
inside those columns. Canonical equivalence is applied where an ASCII delimiter has an
equivalent code point (``_CANONICAL_ASCII``) and, for qualifier names, through NFC
(``canonical_key``). ASCII-only text behaves identically to the reference.

The ``Foundation`` character-set operations (``is_foundation_*``, ``trim_*``) work per code
point and need no cluster logic.
"""

import re
import unicodedata

from .models import NEWLINES as NEWLINES


def _points(*spans: int | tuple[int, int]) -> frozenset[str]:
    points: set[str] = set()
    for span in spans:
        low, high = span if isinstance(span, tuple) else (span, span)
        points.update(chr(point) for point in range(low, high + 1))
    return frozenset(points)


# ``CharacterSet.whitespaces``: includes U+200B, excludes every line break.
FOUNDATION_WHITESPACE = _points(
    0x09, 0x20, 0xA0, 0x1680, (0x2000, 0x200B), 0x202F, 0x205F, 0x3000
)
# ``CharacterSet.whitespacesAndNewlines``.
FOUNDATION_WHITESPACE_AND_NEWLINES = FOUNDATION_WHITESPACE | _points(
    (0x0A, 0x0D), 0x85, 0x2028, 0x2029
)
# First code points for which ``Character.isWhitespace`` is true (Unicode White_Space):
# unlike the Foundation sets it excludes U+200B.
CHARACTER_WHITESPACE = _points(
    (0x09, 0x0D), 0x20, 0x85, 0xA0, 0x1680, (0x2000, 0x200A), 0x2028, 0x2029, 0x202F, 0x205F,
    0x3000,
)
# ``Character.isNumber`` is true when the first code point has a Unicode numeric type, which
# is ``unicodedata.numeric(c, None) is not None`` plus these code points that the reference
# runtime's newer Unicode tables add to Python 3.14's Unicode 16.0.
NUMERIC_ADDITIONS = _points(
    (0x11DE0, 0x11DE9), 0x12038, 0x12039, 0x12079, 0x12226, 0x1222B, 0x1230B, 0x1230D, 0x12399,
    (0x16FF4, 0x16FF6),
)


# ---------------------------------------------------------------- cluster boundary data

# General categories whose members join the preceding cluster, corrected by the two tables
# that follow (differences between those categories and the reference's grapheme tables).
_MARK_CATEGORIES = frozenset(("Mn", "Me", "Mc"))
_JOINING_ADDITIONS = _points(
    0x0E33, 0x0EB3, (0x1ACF, 0x1ADD), (0x1AE0, 0x1AEB), 0x200C, 0x200D, 0xFF9E, 0xFF9F,
    0x10EFA, 0x10EFB, (0x11B60, 0x11B67), 0x1E6E3, 0x1E6E6, 0x1E6EE, 0x1E6EF, 0x1E6F5,
    (0x1F3FB, 0x1F3FF), (0xE0020, 0xE007F),
)
_JOINING_REMOVALS = _points(
    0x102B, 0x102C, 0x1038, (0x1062, 0x1064), (0x1067, 0x106D), 0x1083, (0x1087, 0x108C),
    0x108F, (0x109A, 0x109C), 0x1A61, 0x1A63, 0x1A64, 0xAA7B, 0xAA7D, 0x11720, 0x11721,
)
# Code points that join the cluster that follows them.
_PREPEND = _points(
    (0x0600, 0x0605), 0x06DD, 0x070F, 0x0890, 0x0891, 0x08E2, 0x0D4E, 0x110BD, 0x110CD,
    0x111C2, 0x111C3, 0x113D1, 0x1193F, 0x11941, (0x11A84, 0x11A89), 0x11D46, 0x11F02,
)
# Controls never join a neighbor: categories Cc, Cf, Zl and Zp except the members of the
# three tables above, plus these unassigned default-ignorable code points.
_CONTROL_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp"))
_CONTROL_ADDITIONS = _points(
    0x2065, (0xFFF0, 0xFFF8), 0xE0000, (0xE0002, 0xE001F), (0xE0080, 0xE00FF),
    (0xE01F0, 0xE0FFF),
)
_REGIONAL_INDICATORS = ("\U0001f1e6", "\U0001f1ff")
# Code points canonically equivalent to one ASCII character (Greek question mark, Kelvin
# sign, Greek varia).
_CANONICAL_ASCII = {0x037E: ";", 0x212A: "K", 0x1FEF: "`"}

_ASCII_WHITESPACE = "\t\n\x0b\x0c\r "
_ASCII_WHITESPACE_BYTES = _ASCII_WHITESPACE.encode("ascii")
_ASCII_WHITESPACE_AND_DIGITS = _ASCII_WHITESPACE_BYTES + b"0123456789"
_ASCII_WORD = re.compile(r"[^\t\n\x0b\x0c\r ]+")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_FOUNDATION_WHITESPACE_TEXT = "".join(sorted(FOUNDATION_WHITESPACE))
_FOUNDATION_WHITESPACE_AND_NEWLINES_TEXT = "".join(sorted(FOUNDATION_WHITESPACE_AND_NEWLINES))
_ESCAPES = {"\\": "\\\\", "'": "\\'", '"': '\\"', "\0": "\\0", "\n": "\\n", "\r": "\\r",
            "\t": "\\t"}


def _joins_previous(scalar: str) -> bool:
    """An extending mark, a spacing mark or U+200D: never starts a cluster after a
    non-control code point."""
    if scalar < "̀":
        return False
    if scalar in _JOINING_ADDITIONS:
        return True
    return unicodedata.category(scalar) in _MARK_CATEGORIES and scalar not in _JOINING_REMOVALS


def _is_control(scalar: str) -> bool:
    if scalar < "\x7f":
        return scalar < " "
    if scalar in _CONTROL_ADDITIONS:
        return True
    return (
        unicodedata.category(scalar) in _CONTROL_CATEGORIES
        and scalar not in _PREPEND
        and scalar not in _JOINING_ADDITIONS
    )


def _hangul(scalar: str) -> str:
    """Hangul syllable type of a code point: L, V, T, LV, LVT or ``""``."""
    if scalar < "ᄀ" or scalar > "ퟻ":
        return ""
    point = ord(scalar)
    if 0x1100 <= point <= 0x115F or 0xA960 <= point <= 0xA97C:
        return "L"
    if 0x1160 <= point <= 0x11A7 or 0xD7B0 <= point <= 0xD7C6:
        return "V"
    if 0x11A8 <= point <= 0x11FF or 0xD7CB <= point <= 0xD7FB:
        return "T"
    if 0xAC00 <= point <= 0xD7A3:
        return "LV" if (point - 0xAC00) % 28 == 0 else "LVT"
    return ""


_HANGUL_FOLLOWERS = {
    "L": ("L", "V", "LV", "LVT"), "LV": ("V", "T"), "V": ("V", "T"), "LVT": ("T",), "T": ("T",),
}


def _cluster_end(text: str, start: int) -> int:
    """Index just past the cluster that starts at ``start`` (a cluster boundary)."""
    size = len(text)
    scalar = text[start]
    if scalar == "\r":
        return start + 2 if start + 1 < size and text[start + 1] == "\n" else start + 1
    if _is_control(scalar):
        return start + 1
    end = start
    while text[end] in _PREPEND:
        end += 1
        if end == size or _is_control(text[end]):
            return end
    kind = _hangul(text[end])
    first = text[end]
    end += 1
    if kind:
        while end < size:
            following = _hangul(text[end])
            if following not in _HANGUL_FOLLOWERS[kind]:
                break
            kind = following
            end += 1
    elif (
        _REGIONAL_INDICATORS[0] <= first <= _REGIONAL_INDICATORS[1]
        and end < size
        and _REGIONAL_INDICATORS[0] <= text[end] <= _REGIONAL_INDICATORS[1]
    ):
        end += 1
    while end < size and _joins_previous(text[end]):
        end += 1
    return end


def _simple(text: str) -> bool:
    """True when every code point of ``text`` is its own cluster for certain."""
    return text.isascii() and "\r\n" not in text


def _stands_alone(text: str, index: int) -> bool:
    """True when the ASCII delimiter or space at ``index`` is a whole cluster: nothing is
    prepended to it and no mark follows it."""
    if _is_control(text[index]):
        return not (
            text.startswith("\r\n", index)
            or (index > 0 and text.startswith("\r\n", index - 1))
        )
    if index and text[index - 1] in _PREPEND:
        return False
    return index + 1 == len(text) or not _joins_previous(text[index + 1])


def characters(text: str) -> list[str]:
    """The clusters of ``text`` in order (``Array(text)``,
    ``reference GenBank.swift:32``)."""
    if _simple(text):
        return list(text)
    clusters = []
    start, size = 0, len(text)
    while start < size:
        end = _cluster_end(text, start)
        clusters.append(text[start:end])
        start = end
    return clusters


def split_at(text: str, count: int) -> tuple[str, str]:
    """``(prefix(count), dropFirst(count))``: the first ``count`` clusters and the rest
    (``reference GenBank.swift:118-119,145-146``)."""
    if _simple(text):
        return text[:count], text[count:]
    index, size = 0, len(text)
    while count > 0 and index < size:
        index = _cluster_end(text, index)
        count -= 1
    return text[:index], text[index:]


def is_foundation_whitespace(scalar: str) -> bool:
    """``CharacterSet.whitespaces.contains``: membership in ``FOUNDATION_WHITESPACE``
    (the set trimmed at ``reference GenBank.swift:118-119``)."""
    return scalar in FOUNDATION_WHITESPACE


def is_foundation_whitespace_or_newline(scalar: str) -> bool:
    """``CharacterSet.whitespacesAndNewlines.contains``. FASTA residue lines skip exactly
    these code points (``reference Sequences.swift:22``)."""
    return scalar in FOUNDATION_WHITESPACE_AND_NEWLINES


def is_whitespace(character: str) -> bool:
    """``Character.isWhitespace`` of a cluster: its first code point is in
    ``CHARACTER_WHITESPACE`` (``reference Sequences.swift:175,281``,
    ``reference GenBank.swift:77,108,200,276``)."""
    return character[:1] in CHARACTER_WHITESPACE


def is_newline(character: str) -> bool:
    """``Character.isNewline``: the first code point is in ``NEWLINES`` (LF, VT, FF, CR,
    U+0085, U+2028, U+2029) (``reference Models.swift:59``,
    ``reference Sequences.swift:74``, ``reference Storage.swift:263,318``)."""
    return character[:1] in NEWLINES


def is_number(character: str) -> bool:
    """``Character.isNumber`` of a cluster: its first code point has a numeric type (see
    ``NUMERIC_ADDITIONS``). True for digits, letter-like numerals, fractions and numeric
    ideographs in any script, not only ASCII (``reference GenBank.swift:108``)."""
    first = character[:1]
    if not first:
        return False
    return unicodedata.numeric(first, None) is not None or first in NUMERIC_ADDITIONS


def trim_whitespace(text: str) -> str:
    """``trimmingCharacters(in: .whitespaces)``: strip leading and trailing code points in
    ``FOUNDATION_WHITESPACE``. Line breaks are kept
    (``reference GenBank.swift:85,118-119,145-146``,
    ``reference Sequences.swift:258``)."""
    return text.strip(_FOUNDATION_WHITESPACE_TEXT)


def trim_whitespace_and_newlines(text: str) -> str:
    """``trimmingCharacters(in: .whitespacesAndNewlines)``: strip leading and trailing code
    points in ``FOUNDATION_WHITESPACE_AND_NEWLINES``
    (``reference Storage.swift:182,262,317``, ``reference Engine.swift:236``)."""
    return text.strip(_FOUNDATION_WHITESPACE_AND_NEWLINES_TEXT)


def drop_leading_whitespace(text: str) -> str:
    """``drop(while: { $0.isWhitespace })``: remove leading clusters that are whitespace
    (``reference Sequences.swift:174-175,281``)."""
    if text.isascii():
        return text.lstrip(_ASCII_WHITESPACE)
    index, size = 0, len(text)
    while index < size and text[index] in CHARACTER_WHITESPACE:
        index = _cluster_end(text, index)
    return text[index:]


def split_whitespace(text: str) -> list[str]:
    """``split(whereSeparator: { $0.isWhitespace })``: nonempty runs between whitespace
    clusters, in order (``reference GenBank.swift:77``,
    ``reference Sequences.swift:276``)."""
    if text.isascii():
        return _ASCII_WORD.findall(text)
    words = []
    start = index = 0
    size = len(text)
    while index < size:
        end = _cluster_end(text, index)
        if text[index] in CHARACTER_WHITESPACE:
            if index > start:
                words.append(text[start:index])
            start = end
        index = end
    if size > start:
        words.append(text[start:])
    return words


def _filter(text: str, numbers: bool) -> str:
    kept = []
    index, size = 0, len(text)
    while index < size:
        end = _cluster_end(text, index)
        first = text[index]
        if first not in CHARACTER_WHITESPACE and not (numbers and is_number(first)):
            kept.append(text[index:end])
        index = end
    return "".join(kept)


def remove_whitespace(text: str) -> str:
    """``filter { !$0.isWhitespace }``: used for supplied ``/translation`` values and CDS
    locations (``reference GenBank.swift:200,276``)."""
    if text.isascii():
        return text.encode("ascii").translate(None, _ASCII_WHITESPACE_BYTES).decode("ascii")
    return _filter(text, numbers=False)


def remove_whitespace_and_numbers(text: str) -> str:
    """``filter { !$0.isWhitespace && !$0.isNumber }``: the residues of one GenBank ORIGIN
    line (``reference GenBank.swift:108``)."""
    if text.isascii():
        return text.encode("ascii").translate(None, _ASCII_WHITESPACE_AND_DIGITS).decode("ascii")
    return _filter(text, numbers=True)


def has_prefix(text: str, prefix: str) -> bool:
    """Swift ``hasPrefix`` for an ASCII ``prefix``: the prefix must end on a cluster boundary
    of ``text`` (``">"`` is not a prefix of ``">" + U+0301``) and compares by canonical
    equivalence (``reference Sequences.swift:174,177,183,249,282``,
    ``reference GenBank.swift:69,90,101,112,127``)."""
    size = len(prefix)
    if not size:
        return True
    if not text.startswith(prefix):
        head = text[:size]
        if head.isascii() or head.translate(_CANONICAL_ASCII) != prefix:
            return False
    if size == len(text):
        return True
    if _is_control(prefix[-1]):
        return not text.startswith("\r\n", size - 1)
    return not _joins_previous(text[size])


def has_suffix(text: str, suffix: str) -> bool:
    """Swift ``hasSuffix`` for an ASCII ``suffix``: it must begin on a cluster boundary of
    ``text`` (``reference GenBank.swift:277,280,404``)."""
    start = len(text) - len(suffix)
    if start < 0:
        return False
    if not text.endswith(suffix):
        tail = text[start:]
        if tail.isascii() or tail.translate(_CANONICAL_ASCII) != suffix:
            return False
    if not suffix or start == 0:
        return True
    if _is_control(suffix[0]):
        return not text.startswith("\r\n", start - 1)
    return text[start - 1] not in _PREPEND


def find_character(text: str, character: str, start: int = 0) -> int:
    """Index in code points of the first cluster equal to the ASCII ``character``, or -1
    (``firstIndex(of:)``, ``reference Sequences.swift:285``). The search begins at
    the cluster boundary ``start``."""
    search = text
    if not text.isascii() and character in _CANONICAL_ASCII.values():
        search = text.translate(_CANONICAL_ASCII)
    index = search.find(character, start)
    if index < 0 or _simple(text):
        return index
    while index >= 0 and not _stands_alone(text, index):
        index = search.find(character, index + 1)
    return index


def split_character(
    text: str, separator: str, limit: int = -1, keep_empty: bool = True
) -> list[str]:
    """``split(separator:maxSplits:omittingEmptySubsequences:)`` for an ASCII separator: at
    most ``limit`` splits (unlimited when negative) at clusters equal to ``separator``
    (``reference GenBank.swift:129-130,148``). Like the reference, splits that would
    yield an omitted empty piece do not count toward ``limit``."""
    pieces = []
    start = 0
    while limit < 0 or len(pieces) < limit:
        index = find_character(text, separator, start)
        if index < 0:
            break
        if keep_empty or index > start:
            pieces.append(text[start:index])
        start = index + 1
    if keep_empty or start < len(text):
        pieces.append(text[start:])
    return pieces


def replace_character(text: str, old: str, new: str) -> str:
    """Foundation ``replacingOccurrences(of:with:)`` for one ASCII character
    (``reference GenBank.swift:253``). Unlike the cluster operations above, that
    search only refuses an occurrence that is directly followed by an extending mark; a
    spacing mark, U+200D or a prepended mark does not protect it. Extending marks are
    approximated as the trailing marks that are not in category ``Mc``, which leaves out the
    few ``Mc`` code points the reference counts as extending."""
    if text.isascii():
        return text.replace(old, new)
    pieces = []
    start = 0
    while (index := text.find(old, start)) >= 0:
        following = text[index + 1 : index + 2]
        extended = (
            following not in ("", "\u200d", "\u0e33", "\u0eb3")
            and _joins_previous(following)
            and unicodedata.category(following) != "Mc"
        )
        pieces.append(text[start:index] + (old if extended else new))
        start = index + 1
    pieces.append(text[start:])
    return "".join(pieces)


def canonical_key(text: str) -> str:
    """A key under which canonically equivalent strings collide, as the reference's
    dictionaries of qualifier names do (``reference GenBank.swift:57``)."""
    return text if text.isascii() else unicodedata.normalize("NFC", text)


def parse_int(text: str) -> int | None:
    """Swift ``Int(String)``: an optional ``+`` or ``-`` and one or more ASCII digits,
    nothing else (no whitespace, underscores, other scripts' digits, decimal point or
    exponent), within the signed 64-bit range; otherwise ``None``. Leading zeros are fine
    (``reference GenBank.swift:80,239,245,304``,
    ``reference Exports.swift:133-136``)."""
    if not _INTEGER.fullmatch(text):
        return None
    # Int accepts arbitrarily many leading zeroes. Limit the significant digits before
    # conversion, including on Python builds with a decimal conversion length limit.
    digits = text.lstrip("+-0")
    if len(digits) > 19:
        return None
    value = int(digits or "0")
    if text.startswith("-"):
        value = -value
    return value if -(1 << 63) <= value < (1 << 63) else None


def _escaped(scalar: str, force: bool) -> str | None:
    escape = _ESCAPES.get(scalar)
    if escape is not None:
        return escape
    point = ord(scalar)
    if point < 0x80:
        return f"\\u{{{point:02X}}}" if point < 0x20 or point == 0x7F else None
    if not force:
        return None
    return f"\\u{{{point:04X}}}" if point <= 0xFFFF else f"\\u{{{point:08X}}}"


def debug_description(text: str) -> str:
    """Swift ``String.debugDescription``, used to quote an offending symbol in messages
    (``reference Sequences.swift:35,83``).

    The text is wrapped in double quotes. ``"``, ``'`` and ``\\`` are backslash-escaped; NUL
    is ``\\0``, TAB ``\\t``, LF ``\\n``, CR ``\\r``; every other C0 control and U+007F is
    ``\\u{XX}`` with two uppercase hexadecimal digits. Printable ASCII is literal. Non-ASCII
    code points are literal, except those that would merge with a neighboring quote or
    escape into one cluster (a mark right after the opening quote or after an escape, a
    prepended mark right before the closing quote), which are ``\\u{XXXX}`` with four
    uppercase hexadecimal digits, eight above U+FFFF.
    """
    pieces: list[str] = []
    after_ascii = True  # the previous piece ends with an ASCII character
    for scalar in text:
        escape = _escaped(scalar, force=False)
        if escape is None and after_ascii and _joins_previous(scalar):
            escape = _escaped(scalar, force=True)
        pieces.append(scalar if escape is None else escape)
        after_ascii = escape is not None
    tail: list[str] = []
    while pieces and pieces[-1] in _PREPEND:
        tail.append(_escaped(pieces.pop(), force=True) or "")
    return '"' + "".join(pieces) + "".join(reversed(tail)) + '"'
