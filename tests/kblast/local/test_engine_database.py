"""Local import, database qualification, rebuild and preparation of saved inputs."""

import gzip
import hashlib
import threading
from contextlib import closing
from pathlib import Path

import pytest

from kblast.local import engine as engine_module
from kblast.local import workspace as storage
from kblast.local.engine import (
    ALIAS_DATABASE,
    ALIAS_FASTA,
    DATABASE_TITLE,
    Engine,
    compress_genbank,
)
from kblast.local.library import Library
from kblast.local.models import (
    JOBS,
    STAGING,
    Cancellation,
    Cancelled,
    FilesInput,
    InputRequest,
    ItemInUse,
    LocalError,
    Molecule,
    NameTemplate,
    PasteInput,
    Preferences,
    Role,
    SavedInput,
    SaveRequest,
)
from kblast.local.process import CommandResult, CommandRunner
from kblast.local.sequences import SequenceReader, SequenceWriter
from kblast.local.toolchain import Toolchain, resolve_source

from . import synthetic


@pytest.fixture
def library_open(local_home):
    with closing(Library(local_home / "Läboratoire")) as library:
        yield library


@pytest.fixture
def library_engine(library_open, tmp_path, monkeypatch):
    folder = tmp_path / "simulated"
    tools = Toolchain(
        resolve_source(Preferences(blast_folder=str(folder))),
        paths={n: folder / n for n in ("makeblastdb", "blastdbcmd")},
        versions={"makeblastdb": "makeblastdb: test"},
    )
    runner = CommandRunner()
    calls = []

    def library_run(executable, args, *, workspace, cancel, directory_alias):
        cancel.check()
        calls.append((executable.name, args, directory_alias))
        stdout = workspace.path / f"stdout-{len(calls)}"
        stderr = workspace.path / f"stderr-{len(calls)}"
        stdout.touch()
        stderr.touch()
        if executable.name == "makeblastdb":
            index = "db.pin" if args[args.index("-dbtype") + 1] == "prot" else "db.nin"
            (directory_alias / index).write_bytes(b"index")
        elif "-entry_batch" in args:
            batch = Path(args[args.index("-entry_batch") + 1]).read_text().splitlines()
            assert all(id.startswith("lcl|") for id in batch)
            stdout.write_text("".join(f"{id}\n" for id in batch))
        return CommandResult(0, stdout, stderr)

    monkeypatch.setattr(runner, "run", library_run)
    return Engine(library_open, tools, runner), calls


@pytest.fixture
def library_real(library_open, blast_bin, supervisor):
    source = resolve_source(Preferences(blast_folder=str(blast_bin)))
    runner = CommandRunner(supervisor)
    with library_open.workspace() as workspace:
        tools = Toolchain.detect(source, runner, workspace, Cancellation())
    assert not tools.problems
    return Engine(library_open, tools, runner)


def library_request(molecule=Molecule.PROTEIN, text=">one\nMKWA\n>two\nMHKA", name="dataset"):
    return InputRequest(PasteInput(text), SaveRequest(name), NameTemplate.default(molecule))


def library_reuse(engine, item, role, molecule):
    with engine.library.workspace() as w:
        pins = []
        try:
            dataset = engine.prepare(
                InputRequest(SavedInput(item.manifest.id)), molecule, role, w, Cancellation(), pins
            )
            assert engine.library.in_use(item.manifest.id)
            assert not (w.path / role.value).exists()
            return dataset
        finally:
            for pin in pins:
                pin.release()


def test_build_argv_stages_and_manifest(library_engine):
    engine, calls = library_engine
    stages, notices = [], []
    dataset = engine.create(
        library_request(),
        Role.DATABASE,
        Molecule.PROTEIN,
        Cancellation(),
        stages.append,
        notices.append,
    )
    assert stages == ["Importing subjects", "Building subject database", "Saving database"]
    assert notices == [dataset.manifest]
    assert not engine.library.in_use(dataset.manifest.id)
    assert [name for name, _, _ in calls] == ["makeblastdb", "blastdbcmd", "blastdbcmd"]
    assert calls[0][1] == [
        "-in",
        ALIAS_FASTA,
        "-dbtype",
        "prot",
        "-parse_seqids",
        "-out",
        ALIAS_DATABASE,
        "-title",
        DATABASE_TITLE,
    ]
    assert calls[1][1] == ["-db", ALIAS_DATABASE, "-dbtype", "prot", "-info"]
    assert all(alias == calls[0][2] for _, _, alias in calls)
    assert (
        engine.library.dataset(dataset.manifest.id).manifest.database_version == "makeblastdb: test"
    )
    assert list((engine.library.root / STAGING).iterdir()) == []


@pytest.mark.parametrize("fault", ["warning", "missing", "wrong id", "extra id", "info failure"])
def test_unverified_database_is_not_published(library_engine, monkeypatch, fault):
    engine, _ = library_engine
    run = engine.runner.run

    def library_fault(executable, args, **options):
        result = run(executable, args, **options)
        if fault == "warning" and executable.name == "makeblastdb":
            # The marker starts in one read buffer and ends in the next.
            result.stderr.write_bytes(b" " * (32768 - 3) + b"fAsTa-rEaDeR: repaired input\n")
        if fault == "info failure" and "-info" in args:
            raise LocalError("Could not open test database.")
        if "-entry_batch" in args:
            content = {
                "missing": b"kb1\n",
                "wrong id": b"kb1\nlcl|wrong\n",
                "extra id": b"kb1\nkb2\nkb3\n",
            }
            if fault in content:
                result.stdout.write_bytes(content[fault])
        return result

    monkeypatch.setattr(engine.runner, "run", library_fault)
    message = {"warning": "input-reading", "info failure": "Could not open"}.get(
        fault, "identifiers"
    )
    with pytest.raises(LocalError, match=message):
        engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, Cancellation())
    assert engine.library.items(False) == []
    assert not list((engine.library.root / STAGING).iterdir())


def test_warm_reuse_and_index_validation(library_engine, monkeypatch):
    engine, calls = library_engine
    item = engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, Cancellation())
    before = {p: (p.stat().st_mtime_ns, p.stat().st_ino) for p in item.directory.iterdir()}
    calls.clear()

    def library_forbidden(*args, **kwargs):
        pytest.fail("Warm saved input did expensive preparation")

    for owner, attr in (
        (engine, "build_database"),
        (engine.runner, "run"),
        (engine_module, "import_input"),
        (engine_module, "SequenceReader"),
        (storage, "copy_tree"),
        (storage, "allocated_bytes"),
        (hashlib, "sha256"),
    ):
        monkeypatch.setattr(owner, attr, library_forbidden)
    assert library_reuse(engine, item, Role.DATABASE, Molecule.PROTEIN) == item
    assert before == {p: (p.stat().st_mtime_ns, p.stat().st_ino) for p in item.directory.iterdir()}
    assert not calls
    for role, molecule in ((Role.QUERY, Molecule.PROTEIN), (Role.DATABASE, Molecule.NUCLEOTIDE)):
        with pytest.raises(LocalError, match="wrong role or molecule"):
            library_reuse(engine, item, role, molecule)
    index = item.directory / "db.pin"
    index.rename(item.directory / "db.00.pin")
    engine.validate_database(item)
    index.touch()
    with pytest.raises(LocalError, match="unusable"):
        engine.validate_database(item)
    index.unlink()
    index.symlink_to(item.directory / "db.00.pin")
    with pytest.raises(LocalError, match="unusable"):
        engine.validate_database(item)
    index.unlink()
    (item.directory / "db.00.pin").unlink()
    with pytest.raises(LocalError, match="indices are missing"):
        library_reuse(engine, item, Role.DATABASE, Molecule.PROTEIN)
    assert not engine.library.in_use(item.manifest.id)


@pytest.mark.parametrize(("name", "error"), [("cancel", Cancelled), ("failure", LocalError)])
def test_cancel_or_failure_after_save_retains_item(library_engine, name, error):
    engine, calls = library_engine
    request = library_request(name=name)
    token = Cancellation()
    notices = []
    stages = []

    def library_saved(manifest):
        notices.append(manifest)
        assert engine.library.in_use(manifest.id)
        if name == "failure":
            raise LocalError("Later operation failed.")
        token.cancel()

    with pytest.raises(error):
        engine.create(request, Role.QUERY, Molecule.PROTEIN, token, stages.append, library_saved)
    assert stages == ["Importing queries", "Saving queries"]
    assert engine.library.collision(name, Role.QUERY).manifest == notices[0]
    assert not engine.library.in_use(notices[0].id)
    assert not calls and list((engine.library.root / STAGING).iterdir()) == []


def test_bad_batch_and_invalid_create_preserve_sources(library_engine, tmp_path):
    engine, _ = library_engine
    good = tmp_path / "good.fa"
    bad = tmp_path / "bad.fa"
    good.write_bytes(b">one\nMKWA\n")
    bad.write_bytes(b">two\n_invalid\n")
    for source in (FilesInput((good, bad)), SavedInput("unused")):
        with pytest.raises(LocalError):
            engine.create(
                InputRequest(source, SaveRequest("item")),
                Role.QUERY,
                Molecule.PROTEIN,
                Cancellation(),
            )
    with pytest.raises(LocalError, match="Library name"):
        engine.create(
            InputRequest(PasteInput("MKWA")), Role.QUERY, Molecule.PROTEIN, Cancellation()
        )
    assert good.read_bytes() == b">one\nMKWA\n" and bad.read_bytes() == b">two\n_invalid\n"
    assert not engine.library.items(False) and not list((engine.library.root / STAGING).iterdir())


def test_cancel_during_import(library_engine, monkeypatch):
    engine, calls = library_engine
    token = Cancellation()
    append = SequenceWriter.append

    def library_append(writer, *args, **kwargs):
        append(writer, *args, **kwargs)
        assert writer.count == 1
        token.cancel()

    monkeypatch.setattr(SequenceWriter, "append", library_append)
    with pytest.raises(Cancelled):
        engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, token)
    assert not calls and not engine.library.items(False)
    assert not list((engine.library.root / STAGING).iterdir())


def test_rebuild_pin_and_concurrent_rename(library_engine):
    engine, _ = library_engine
    item = engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, Cancellation())
    id = item.manifest.id

    def library_stage(stage):
        assert stage == "Rebuilding database" and engine.library.in_use(id)
        with pytest.raises(ItemInUse):
            engine.library.delete(id)
        engine.library.rename(id, "latest name")

    rebuilt = engine.rebuild(id, Cancellation(), library_stage)
    assert rebuilt.manifest.id == id and rebuilt.manifest.name == "latest name"
    assert not engine.library.in_use(id)
    with engine.library.pin(id), pytest.raises(ItemInUse):
        engine.rebuild(id, Cancellation())


def test_compressed_source_is_reproducible_and_cancellable(tmp_path):
    source = tmp_path / "original"
    source.write_bytes(b"x" * (2 << 20))
    copies = [tmp_path / f"copy-{i}.gz" for i in range(2)]
    for copy in copies:
        compress_genbank(source, copy, Cancellation())
    assert copies[0].read_bytes() == copies[1].read_bytes()
    header = copies[0].read_bytes()[:10]
    assert not header[3] & 8 and header[4:8] == bytes(4)
    assert gzip.decompress(copies[0].read_bytes()) == source.read_bytes()

    class library_cancel(Cancellation):
        checks = 0

        def check(self):
            self.checks += 1
            if self.checks == 3:
                self.cancel()
            super().check()

    with pytest.raises(Cancelled):
        compress_genbank(source, tmp_path / "cancelled", library_cancel())


@pytest.mark.parametrize("molecule", [Molecule.PROTEIN, Molecule.NUCLEOTIDE])
def test_real_build_rebuild_and_reuse_in_spaced_quoted_paths(library_real, molecule, tmp_path):
    engine = library_real
    if molecule is Molecule.PROTEIN:
        sequence = synthetic.fixture_protein()
        digest = "0f89c2978d0e01ece198749e292382c1a06a59b6ca69c24dfc87aecd6e53ca6f"
        extensions = ("pin", "phr", "psq")
    else:
        sequence = synthetic.fixture_dna()
        digest = "bb69577c4df2494821eb5e4fa53b3a0cdb8b53b7d71e85744c9a1b9f37af1f80"
        extensions = ("nin", "nhr", "nsq")
    assert hashlib.sha256(sequence.encode()).hexdigest() == digest
    source = tmp_path / "input.fa"
    source.write_text(">duplicate\n" + sequence + "\n>duplicate\n" + sequence[::-1] + "\n")
    req = InputRequest(FilesInput((source,)), SaveRequest("real"), NameTemplate.default(molecule))
    item = engine.create(req, Role.DATABASE, molecule, Cancellation())
    source.unlink()
    assert item.manifest.database_version == engine.tools.versions["makeblastdb"]
    for ext in extensions:
        assert (item.directory / f"db.{ext}").stat().st_size > 0
    index = item.directory / f"db.{extensions[0]}"
    before = (index.stat().st_ino, index.stat().st_mtime_ns, item.manifest_path.read_bytes())
    assert library_reuse(engine, item, Role.DATABASE, molecule) == item
    assert before == (
        index.stat().st_ino,
        index.stat().st_mtime_ns,
        item.manifest_path.read_bytes(),
    )
    index.unlink()
    with pytest.raises(LocalError, match="indices are missing"):
        engine.validate_database(item)
    rebuilt = engine.rebuild(item.manifest.id, Cancellation())
    assert rebuilt.directory == item.directory
    with SequenceReader(rebuilt) as reader:
        assert [reader.sequence(record) for record in reader.each()] == [sequence, sequence[::-1]]
    with engine.library.workspace() as workspace:
        command = engine.runner.run(
            engine.tools.executable("blastdbcmd"),
            ["-db", ALIAS_DATABASE, "-entry", "kb2", "-outfmt", "%s"],
            workspace=workspace,
            directory_alias=rebuilt.directory,
            cancel=Cancellation(),
        )
        assert command.stdout.read_text().splitlines() == [sequence[::-1]]
    assert not list((engine.library.root / JOBS).iterdir())


def test_real_annotation_source_retained(library_real, tmp_path):
    engine = library_real
    first, annotated = tmp_path / "input.fa", tmp_path / "annotated.gbk"
    first.write_text(">duplicate\nMKWA\n")
    content = (
        "LOCUS       SYNTH 1 bp DNA linear\nDEFINITION  Synthetic fixture.\nACCESSION   SYNTH1\n"
        "FEATURES             Location/Qualifiers\n     CDS             UNKNOWN:999..1000\n"
        '                     /gene="trusted"\n                     /translation="MKWH"\n'
        "ORIGIN\n        1 a\n//\n"
    )
    annotated.write_text(content)
    item = engine.create(
        InputRequest(FilesInput((first, annotated)), SaveRequest("annotated")),
        Role.DATABASE,
        Molecule.PROTEIN,
        Cancellation(),
    )
    first.unlink()
    annotated.unlink()

    def library_check_annotation(dataset):
        assert [p.name for p in dataset.annotations.iterdir()] == ["source-1.gbk.gz"]
        assert (
            gzip.decompress((dataset.annotations / "source-1.gbk.gz").read_bytes())
            == content.encode()
        )
        with SequenceReader(dataset) as reader:
            seq = reader.info("kb2", metadata=True)
            assert seq.provenance.location == "UNKNOWN:999..1000" and reader.sequence(seq) == "MKWH"

    library_check_annotation(item)
    library_check_annotation(engine.rebuild(item.manifest.id, Cancellation()))


def test_real_backend_repair_warning_preserves_prior(library_real, tmp_path):
    engine = library_real
    prior = engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, Cancellation())
    source = tmp_path / "bad-translation.gbk"
    content = (
        "LOCUS       TRUSTED 1 bp DNA linear\nFEATURES             Location/Qualifiers\n"
        '     CDS             999..1000\n                     /translation="'
        + synthetic.fixture_protein()
        + '????"\nORIGIN\n        1 a\n//\n'
    )
    source.write_text(content)
    req = InputRequest(FilesInput((source,)), SaveRequest("dataset", prior.manifest.id))
    with pytest.raises(LocalError, match="input-reading|makeblastdb failed"):
        engine.create(req, Role.DATABASE, Molecule.PROTEIN, Cancellation())
    assert engine.library.dataset(prior.manifest.id) == prior and source.read_text() == content
    assert not list((engine.library.root / STAGING).iterdir())


def test_cancel_during_real_database_build(library_real):
    engine = library_real
    token = Cancellation()
    source = ">duplicate\n" + synthetic.fixture_protein() + "\n"
    stop = threading.Event()
    observed = threading.Event()

    def library_watch():
        while not stop.is_set():
            if any((engine.library.root / STAGING).glob("*/database/db.*")):
                observed.set()
                token.cancel()
                return
            stop.wait(0.002)

    watcher = threading.Thread(target=library_watch)

    def library_stage(name):
        if name == "Building subject database":
            watcher.start()

    try:
        with pytest.raises(Cancelled):
            engine.create(
                library_request(text=source * 5000),
                Role.DATABASE,
                Molecule.PROTEIN,
                token,
                library_stage,
            )
    finally:
        stop.set()
        if watcher.ident is not None:
            watcher.join(2)
    assert observed.is_set() and not watcher.is_alive()
    assert not engine.library.items(False) and not list((engine.library.root / STAGING).iterdir())


def test_retirement_failure_reports_durable_replacement(library_engine, monkeypatch):
    engine, _ = library_engine
    prior = engine.create(library_request(), Role.QUERY, Molecule.PROTEIN, Cancellation())

    def library_fail(path):
        raise LocalError("Injected retirement failure.")

    monkeypatch.setattr(storage, "remove", library_fail)
    saved = []
    req = InputRequest(PasteInput("MKLL"), SaveRequest("replacement", prior.manifest.id))
    with pytest.raises(LocalError, match="retirement failure"):
        engine.create(req, Role.QUERY, Molecule.PROTEIN, Cancellation(), saved=saved.append)
    item = engine.library.dataset(prior.manifest.id)
    assert saved == [item.manifest] and item.manifest.name == "replacement"
    assert not engine.library.in_use(prior.manifest.id)
    assert not list((engine.library.root / STAGING).iterdir())


def test_rebuild_preserves_creation_time(library_engine, monkeypatch):
    from kblast.local import library

    engine, _ = library_engine
    first = engine.create(library_request(), Role.DATABASE, Molecule.PROTEIN, Cancellation())
    monkeypatch.setattr(library, "utc_now", lambda: "2030-01-01T00:00:00.000Z")
    rebuilt = engine.rebuild(first.manifest.id, Cancellation())
    assert rebuilt.manifest.created == first.manifest.created


def test_only_exact_reader_title_advisories_pass(tmp_path):
    message = (b"FASTA-Reader: Title ends with at least 50 valid amino acid characters.  "
               b"Was the sequence accidentally put in the title line?")
    path = tmp_path / "stderr"
    path.write_bytes(message + b"\n")
    assert engine_module.check_reader_warnings(path, "blastp", Cancellation())
    for suffix in (b" additional warning", b"\nFASTA-Reader: Ignoring invalid residues"):
        path.write_bytes(message + suffix + b"\n")
        with pytest.raises(LocalError, match="input-reading"):
            engine_module.check_reader_warnings(path, "blastp", Cancellation())


def test_warning_display_budget_keeps_whole_lines_and_checks_all_input(tmp_path):
    path = tmp_path / "stderr"
    full = b"A" * 16_300
    over_budget = b"B" * 90
    oversized = b"C" * 32_800
    path.write_bytes(b"\n".join((full, over_budget, oversized, b"last line")))
    assert engine_module.check_reader_warnings(path, "blastp", Cancellation()) == [
        full.decode(), "last line", "Additional BLAST+ output omitted.",
    ]
    with path.open("ab") as stream:
        stream.write(b"\n" + b" " * 16_380 + b"FASTA-Reader: repaired input\n")
    with pytest.raises(LocalError, match="input-reading"):
        engine_module.check_reader_warnings(path, "blastp", Cancellation())
