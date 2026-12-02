"""Canonical storage, transactional imports and the SQLite/text primitives used by exports."""

import errno
import gzip
import os
import sqlite3
from dataclasses import replace

import pytest

from kblast.local.models import (
    Cancellation,
    Cancelled,
    FilesInput,
    LocalError,
    Manifest,
    NameTemplate,
    NotFound,
    PasteInput,
    Provenance,
    Role,
)
from kblast.local.sequences import (
    READ_CHUNK,
    Lines,
    SequenceReader,
    TextWriter,
    cancellable,
    connect,
    import_input,
)

from .parser_support import (
    NUCLEOTIDE,
    PROTEIN,
    failure,
    first_sequence,
    gb,
    import_files,
    import_text,
    qualifier,
    record,
    sequences,
)

TEMPLATE = NameTemplate.default(PROTEIN)


def test_mixed_files_templates_and_equivalence(tmp_path):
    template = NameTemplate(("protein_id", "record identifier", "CDS coordinates"), " / ")
    data = import_files(
        tmp_path, [("a.fa", ">FASTA protein\nMK\n"), ("b.gbk", gb("ATGAAATAA"))], template=template
    )
    assert sequences(data) == ["MK", "MK"]
    assert record(data, "kb2").name == "TEST001 / 1..9"
    assert record(data, "kb2").provenance.source == "b.gbk"
    assert data.manifest.sources == ("a.fa", "b.gbk")
    assert data.manifest.template == template
    assert Manifest.read(data.directory) == data.manifest


def test_declared_type_and_malformed(tmp_path):
    assert first_sequence(import_text(tmp_path, ">ambiguous alphabet\nACGT\n")) == "ACGT"
    for body, molecule, reason in (
        (">protein\nMKWEL\n", NUCLEOTIDE, "for selected nucleotide type"),
        (">one\nMK\n>empty\n", PROTEIN, "Record empty: no usable protein sequence"),
        ("MKWAAA", PROTEIN, "Use Paste for a raw sequence."),
        (gb("ATGAAATAA").removesuffix("//\n"), PROTEIN, "missing //"),
    ):
        assert reason in failure(
            lambda body=body, molecule=molecule: import_text(tmp_path, body, molecule)
        )


def test_schema1_provenance_without_notes(tmp_path):
    data = import_text(tmp_path, ">old\nmk\n", name="old.fa")
    with sqlite3.connect(data.index) as index:
        index.execute(
            "UPDATE seq SET provenance=?",
            (
                '{"source":"old.fa","record":"old","qualifiers":{},"recordFields":{},"suppliedTranslation":false}',
            ),
        )
    with SequenceReader(data) as reader:
        assert reader.info("kb1", metadata=True).provenance == Provenance(
            source="old.fa", record="old"
        )


def test_index_is_seekable_by_byte_offset_and_names_are_independent_of_ids(tmp_path):
    documents = [
        ("a.fa", ">é dup\nac\n"),
        ("b.gbk", gb("", location="far", qualifiers=qualifier('/translation="mÉ?*"'))),
        ("c.fa", ">é dup\nwx\n>100%_done\nk"),
    ]
    data = import_files(tmp_path / "space ?#%", documents)
    raw = ">kb1 é dup\nAC\n>kb2 abc\nmÉ?*\n>kb3 é dup\nWX\n>kb4 100%_done\nK\n".encode()
    assert data.fasta.read_bytes() == raw
    assert data.manifest.total_length == 10
    with SequenceReader(data) as reader:
        rows = list(reader.each())
        assert all(r.provenance is None for r in rows)
        for i, (row, text) in enumerate(zip(rows, ("AC", "mÉ?*", "WX", "K"), strict=True), 1):
            assert row.ordinal == i and row.id == f"kb{i}" and row.length == len(text.encode())
            assert raw[row.offset : row.offset + row.length] == text.encode()
            assert reader.sequence(reader.info("lcl|" + row.id)) == text
        assert reader.count("DUP") == 2
        assert reader.page(offset=1, limit=1, filter="DuP") == [rows[2]]
        assert reader.page(filter="%_") == [rows[3]]
        assert reader.count("É") == 0  # SQLite lower() only folds ASCII.
        assert reader.page(offset=100) == []
        assert reader.info("kb2", metadata=True).provenance.supplied_translation
        with pytest.raises(NotFound, match="unknown local sequence ID: kb99"):
            reader.info("lcl|kb99")
        with pytest.raises(LocalError, match="incomplete"):
            reader.sequence(replace(rows[-1], length=2**60))
    with sqlite3.connect(data.index) as db:
        assert [c[1] for c in db.execute("PRAGMA table_info(seq)")] == [
            "id",
            "ordinal",
            "name",
            "length",
            "offset",
            "provenance",
        ]
    data.fasta.write_bytes(raw[:-3])
    with SequenceReader(data) as reader, pytest.raises(LocalError, match="incomplete"):
        reader.sequence(reader.info("kb4"))


def test_batch_failure_rolls_back_all_rows_and_preserves_originals(tmp_path):
    good, bad = tmp_path / "good.fa", tmp_path / "bad.fa"
    good.write_bytes(b">works\nMK\n")
    bad.write_bytes(b">bad\n_too early")
    dest = tmp_path / "staged"
    with pytest.raises(
        LocalError, match=r"Could not import bad.fa: Record bad:.*No item was imported\."
    ):
        import_input(FilesInput((good, bad)), PROTEIN, Role.QUERY, TEMPLATE, dest, Cancellation())
    assert not (dest / "manifest.json").exists()
    with sqlite3.connect(dest / "sequences.sqlite") as db:
        assert db.execute("SELECT count(*) FROM seq").fetchone() == (0,)
    assert good.read_bytes() == b">works\nMK\n" and bad.read_bytes() == b">bad\n_too early"


@pytest.mark.parametrize("operation", ["rewrite", "replace", "unlink"])
def test_changed_source_invalidates_entire_import(tmp_path, operation):
    def change(src, dest):
        content = src.read_bytes()
        if operation == "rewrite":
            src.write_bytes(content + b"\n")
        elif operation == "replace":
            stamp = src.stat()
            other = src.with_suffix(".replacement")
            other.write_bytes(content)
            os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            other.replace(src)
        else:
            src.unlink()

    original = tmp_path / "a.gbk"
    original.write_text(gb("ATGAAATAA"))
    dest = tmp_path / "stage"
    with pytest.raises(LocalError, match="source file changed while it was being imported"):
        import_input(
            FilesInput((original,)), PROTEIN, Role.DATABASE, TEMPLATE, dest, Cancellation(), change
        )
    assert not (dest / "manifest.json").exists()


@pytest.mark.parametrize("role", [Role.DATABASE, Role.QUERY])
def test_retain_only_annotated_database_sources_at_input_ordinals(tmp_path, role):
    source = gb("ATGAAATAA").encode()
    paths = []

    def retain(src, dest):
        dest.write_bytes(gzip.compress(src.read_bytes(), mtime=0))
        paths.append(dest)

    data = import_files(
        tmp_path,
        [("a.fa", ">a\nmk"), ("b.gbk", source), ("c.gbk", source)],
        role=role,
        retain=retain,
    )
    assert data.manifest.sequence_count == 3
    if role is Role.DATABASE:
        assert paths == [data.annotations / f"source-{n}.gbk.gz" for n in (1, 2)]
        assert all(gzip.decompress(p.read_bytes()) == source for p in paths)
    else:
        assert not paths and not data.annotations.exists()


class CancelAfter(Cancellation):
    def __init__(self, checks):
        super().__init__()
        self.remaining = checks

    def check(self):
        self.remaining -= 1
        if self.remaining == 0:
            self.cancel()
        super().check()


def test_cancel_before_and_during_parse(tmp_path):
    cancelled = Cancellation()
    cancelled.cancel()
    for name, token in (("early", cancelled), ("during", CancelAfter(10_000))):
        dest = tmp_path / name
        with pytest.raises(Cancelled):
            import_input(
                PasteInput(">a\nMK\n" * 50_000), PROTEIN, Role.QUERY, TEMPLATE, dest, token
            )
        assert not (dest / "manifest.json").exists()
        assert not (dest / "paste.input").exists()
        if (dest / "sequences.sqlite").exists():
            with sqlite3.connect(dest / "sequences.sqlite") as db:
                assert db.execute("SELECT count(*) FROM seq").fetchone() == (0,)


def test_line_reader_preserves_bom_and_has_bounded_cancellable_reads(tmp_path):
    path = tmp_path / "input"
    path.write_bytes(b"\xef\xbb\xbftext\r\n\n\r\nlast\r")
    assert list(Lines(path)) == ["\ufefftext", "", "", "last"]
    path.write_bytes(b"x" * (READ_CHUNK * 4))
    lines = Lines(path, CancelAfter(3))
    with pytest.raises(Cancelled):
        next(lines)
    assert list(lines) == []
    for raw, reason in (
        (b"\xff", "Input is not UTF-8 text."),
        (b"\xfe\n", "Input is not valid UTF-8 text. Export it as UTF-8 FASTA or GenBank."),
    ):
        path.write_bytes(raw)
        lines = Lines(path)
        assert failure(lambda lines=lines: next(lines)) == reason
        assert list(lines) == []


def test_sqlite_connection_modes_and_cancellation(tmp_path):
    path = tmp_path / "literal %23#? 空.sqlite"
    with pytest.raises(LocalError, match="Cannot open local sequence index"):
        connect(path, read_only=True)
    assert not path.exists()
    db = connect(path)
    try:
        for pragma, expected in (
            ("busy_timeout", 5000),
            ("cache_size", -2048),
            ("cache_spill", 512),
            ("journal_mode", "delete"),
            ("synchronous", 2),
            ("temp_store", 1),
        ):
            assert db.execute(f"PRAGMA {pragma}").fetchone()[0] == expected
        db.execute("CREATE TABLE example(n INTEGER)")
        token = Cancellation()
        query = "WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x < 10000) SELECT sum(x) FROM n"
        token.cancel()
        with pytest.raises(Cancelled), cancellable(db, token):
            db.execute(query).fetchone()
        assert db.execute(query).fetchone()[0] == 50_005_000
        with pytest.raises(sqlite3.OperationalError, match="no such table"), cancellable(db, token):
            db.execute("SELECT * FROM missing")
    finally:
        db.close()
    read_only = connect(path, read_only=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            read_only.execute("INSERT INTO example VALUES(2)")
    finally:
        read_only.close()


def test_text_writer_preserves_partial_inode_and_rejects_symlinks(tmp_path, monkeypatch):
    path = tmp_path / "partial"
    path.write_text("stale")
    inode = path.stat().st_ino
    writer = TextWriter(path)
    writer.write("á")
    assert writer.offset == 2 and path.read_bytes() == "á".encode()
    writer.write_bytes(b"b")
    writer.finish()
    writer.close()
    assert path.read_bytes() == "áb".encode() and path.stat().st_ino == inode
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(LocalError, match="Cannot create alias"):
        TextWriter(alias)
    assert path.read_bytes() == "áb".encode()

    def full(fd, buf):
        raise OSError(errno.ENOSPC, "No space left on device")

    writer = TextWriter(tmp_path / "out")
    writer.write("content")
    monkeypatch.setattr(os, "write", full)
    with pytest.raises(LocalError, match="Cannot write out: No space left on device"):
        writer.finish()


@pytest.mark.parametrize(
    "name", ["sequences.fa", "sequences.sqlite", "paste.input", "manifest.json"]
)
def test_import_never_truncates_existing_staged_files(tmp_path, name):
    src = tmp_path / "external"
    src.write_bytes(b"original")
    stage = tmp_path / "stage"
    stage.mkdir()
    os.link(src, stage / name)
    with pytest.raises(LocalError):
        import_input(PasteInput("MK"), PROTEIN, Role.QUERY, TEMPLATE, stage, Cancellation())
    assert (stage / name).samefile(src)
    assert src.read_bytes() == b"original"


def test_paste_cleanup_failure_prevents_publication(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    unlink = os.unlink

    def refuse_paste(path, *args, **kwargs):
        if path == stage / "paste.input":
            raise PermissionError("locked")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", refuse_paste)
    with pytest.raises(LocalError, match="temporary pasted input could not be removed"):
        import_input(PasteInput("MK"), PROTEIN, Role.QUERY, TEMPLATE, stage, Cancellation())
    assert not (stage / "manifest.json").exists()


def test_manifest_write_failure_leaves_caller_owned_staging(tmp_path, monkeypatch):
    stage = tmp_path / "stage"

    def refuse_manifest(self, directory):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Manifest, "write", refuse_manifest)
    with pytest.raises(LocalError, match="Cannot write the imported item's manifest"):
        import_input(PasteInput("MK"), PROTEIN, Role.QUERY, TEMPLATE, stage, Cancellation())
    assert stage.is_dir() and not (stage / "manifest.json").exists()
