"""Library transactions, reference counts and recovery against isolated storage."""

import errno
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from kblast.local import workspace as storage
from kblast.local.library import ALREADY_OPEN, Library
from kblast.local.models import (
    INSTANCE_LOCK_NAME,
    JOBS,
    MANIFEST_NAME,
    STAGING,
    Cancellation,
    Cancelled,
    ItemInUse,
    LocalError,
    Manifest,
    Molecule,
    NameConflict,
    NameTemplate,
    NotFound,
    PasteInput,
    Preferences,
    Role,
    SaveRequest,
    is_uuid,
    new_uuid,
)
from kblast.local.sequences import SequenceReader, import_input


@pytest.fixture
def library_open(local_home):
    with closing(Library(local_home)) as library:
        yield library


def library_stage(workspace, sequence="MKWA", role=Role.QUERY):
    return import_input(
        PasteInput(">sequence\n" + sequence),
        Molecule.PROTEIN,
        role,
        NameTemplate.default(Molecule.PROTEIN),
        workspace.path / new_uuid(),
        Cancellation(),
    )


def library_save(library, workspace, name, sequence="MKWA", role=Role.QUERY):
    return library.publish(
        library_stage(workspace, sequence, role), SaveRequest(name), Cancellation()
    )


def library_sequence(dataset):
    with SequenceReader(dataset) as reader:
        return reader.sequence(reader.info("kb1"))


def test_publish_names_pins_rename_replace(library_open):
    library = library_open
    with library.workspace(staging=True) as workspace:
        item = library_save(library, workspace, "  Café  ")
        id = item.manifest.id
        assert is_uuid(id) and item.directory == library.root / Role.QUERY.folder / id
        assert item.manifest.name == "Café"
        assert library.collision("CAFE\u0301", Role.QUERY).id == id
        assert library.collision("Café", Role.DATABASE) is None
        next_item = library_stage(workspace, "MKKK")
        first = library.pin(id)
        with library.pin(id):
            first.release()
            first.release()
            assert library.in_use(id)
            with pytest.raises(ItemInUse) as error:
                library.delete(id)
            assert error.value.to_json()["pinned"] == {"id": id, "name": "Café"}
            with pytest.raises(ItemInUse):
                library.publish(next_item, SaveRequest("Café", id), Cancellation())
            with pytest.raises(ItemInUse):
                library.rebuild_stage(id, workspace)
            with pytest.raises(NameConflict) as conflict:
                library.publish(next_item, SaveRequest("CAFÉ"), Cancellation())
            assert conflict.value.in_use and conflict.value.item_id == id
            fasta_before = item.fasta.stat()
            library.rename(id, "  Renamed\u200b")
            assert item.manifest.name == "Café"
            assert library.dataset(id).manifest.name == "Renamed"
            assert os.path.samestat(fasta_before, item.fasta.stat())
        assert not library.in_use(id)
        replaced = library.publish(next_item, SaveRequest("Renamed", id), Cancellation())
        assert replaced.directory == item.directory and replaced.manifest.id == id
        assert not next_item.directory.exists()
        assert library_sequence(replaced) == "MKKK"
        assert [(i.id, i.bytes) for i in library.items(False)] == [
            (id, storage.allocated_bytes(replaced.directory))
        ]
        library.delete(id)
        assert library.items(False) == []
        with pytest.raises(NotFound):
            library.dataset(id)


@pytest.mark.parametrize(
    ("first", "equivalent"),
    [
        ("Straße", "STRASSE"),
        ("Σ", "ς"),
        ("ﬃ", "ffi"),
        ("K", "k"),
        ("μ", "µ"),
        ("Å", "A\u030a"),
        ("\u200b café\u2028", "CAFE\u0301"),
    ],
)
def test_unicode_collision(library_open, first, equivalent):
    with library_open.workspace() as w:
        item = library_save(library_open, w, first)
        assert library_open.collision(equivalent, Role.QUERY).id == item.manifest.id
        other = library_save(library_open, w, equivalent, role=Role.DATABASE)
        assert other.manifest.id != item.manifest.id
        with pytest.raises(LocalError, match="across namespaces"):
            staged = library_stage(w)
            library_open.publish(staged, SaveRequest("new", other.manifest.id), Cancellation())


def test_names_namespaces_sort_and_paths(library_open):
    library = library_open
    with library.workspace() as w:
        names = ("Item 10", "item 2", "../untrusted/name", "Ａ")
        items = [library_save(library, w, name) for name in names]
        assert [i.manifest.name for i in library.items(False)] == [
            names[2],
            names[1],
            names[0],
            names[3],
        ]
        assert library.collision("A", Role.QUERY) is None
        assert all(item.directory.parent == library.root / Role.QUERY.folder for item in items)
        with pytest.raises(NameConflict, match="Choose another name"):
            library.rename(items[0].manifest.id, "ITEM 2")
        with pytest.raises(LocalError, match="Only databases"):
            library.rebuild_stage(items[0].manifest.id, w)
        pending = library_stage(w)
        for invalid in ("", " \t\n ", "a\nb", "a\0b", "a\x85b", "a\u2028b"):
            with pytest.raises(LocalError, match="single-line"):
                library.publish(pending, SaveRequest(invalid), Cancellation())
            with pytest.raises(LocalError, match="single-line"):
                library.rename(items[0].manifest.id, invalid)
        for invalid in ("..", "../untrusted/name", items[0].manifest.id.lower()):
            with pytest.raises(NotFound):
                library.delete(invalid)


def test_cancelled_replacement_keeps_prior(library_open, monkeypatch):
    library = library_open
    with library.workspace() as workspace:
        prior = library_save(library, workspace, "original")
        staged = library_stage(workspace, "MKKK")
        request = SaveRequest("original", prior.manifest.id)
        token = Cancellation()
        token.cancel()
        with pytest.raises(Cancelled):
            library.publish(staged, request, token)

        def library_fail(*args):
            raise OSError(errno.ENOSPC, "injected full volume")

        monkeypatch.setattr(storage, "rename_swap", library_fail)
        with pytest.raises(LocalError, match="atomically replace"):
            library.publish(staged, request, Cancellation())
        assert library_sequence(staged) == "MKKK"
        assert library_sequence(library.dataset(prior.manifest.id)) == "MKWA"


@pytest.mark.parametrize(
    ("action", "boundary", "sequence"),
    [
        ("replace", "prepared", "MKWA"),
        ("replace", "published", "MKKK"),
        ("replace", "retired", "MKKK"),
        ("create", "prepared", None),
        ("create", "published", "MKKK"),
        ("delete", "moved", None),
    ],
)
def test_publication_crash_recovery(local_home, action, boundary, sequence):
    with closing(Library(local_home)) as library, library.workspace() as w:
        id = "" if action == "create" else library_save(library, w, "original").manifest.id
    script = """
import os, sys
from pathlib import Path
from kblast.local.library import Library
from kblast.local.models import Cancellation, Molecule, NameTemplate, PasteInput, Role, SaveRequest
from kblast.local.sequences import import_input
root, id, action, boundary = sys.argv[1:]
lib = Library(Path(root))
if action == "delete":
    from kblast.local import workspace as storage
    storage.sync = lambda path: os._exit(77)
    lib.delete(id)
w = lib.workspace(staging=True)
data = import_input(PasteInput("MKKK"), Molecule.PROTEIN, Role.QUERY,
                    NameTemplate.default(Molecule.PROTEIN), w.path / "stage", Cancellation())
def library_checkpoint(point):
    if point == boundary:
        os._exit(77)
lib.publish(data, SaveRequest("original", id or None), Cancellation(), library_checkpoint)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(local_home), id, action, boundary],
        timeout=15,
        check=False,
    )
    assert result.returncode == 77
    with closing(Library(local_home)) as recovered:
        assert list((local_home / STAGING).iterdir()) == []
        items = recovered.items(False)
        assert len(items) == (0 if sequence is None else 1)
        if items:
            assert library_sequence(items[0].dataset) == sequence
            if id:
                assert items[0].id == id


def test_single_instance_and_preferences(local_home, tmp_path):
    from kblast.app import InstanceLock

    local_home.mkdir(mode=0o700)
    alias = tmp_path / "link"
    alias.symlink_to(local_home)
    ncbi = InstanceLock(tmp_path / "runs")
    try:
        with closing(Library(alias)) as library:
            assert library.root == local_home.resolve()
            for name in (Role.QUERY.folder, Role.DATABASE.folder, STAGING, JOBS):
                assert stat.S_IMODE((local_home / name).stat().st_mode) == 0o700
            assert stat.S_IMODE((local_home / INSTANCE_LOCK_NAME).stat().st_mode) == 0o600
            assert library.load_preferences() == Preferences()
            library.save_preferences(Preferences(threads=3))
            with pytest.raises(LocalError) as exc:
                Library(local_home)
            assert str(exc.value) == ALREADY_OPEN
        with closing(Library(local_home)) as reopened:
            assert reopened.load_preferences().threads == 3
            with pytest.raises(LocalError, match="closed"):
                library.workspace()
            library.close()
    finally:
        ncbi.close()


def test_corrupt_items_yield_diagnostics_and_survive(library_open, tmp_path):
    library = library_open
    with library.workspace() as w:
        good = library_save(library, w, "valid")
        folder = good.directory.parent
        invalid = {}
        for reason in (
            "missing",
            "bad json",
            "id mismatch",
            "wrong role",
            "schema",
            "manifest link",
        ):
            path = folder / new_uuid()
            path.mkdir()
            invalid[reason] = path
        (invalid["bad json"] / MANIFEST_NAME).write_bytes(b"{")
        good.manifest.write(invalid["id mismatch"])
        for reason, change in (("wrong role", {"role": Role.DATABASE}), ("schema", {"schema": 3})):
            path = invalid[reason]
            replace(good.manifest, id=path.name, **change).write(path)
        original = tmp_path / "original"
        original.write_bytes(good.manifest_path.read_bytes())
        (invalid["manifest link"] / MANIFEST_NAME).symlink_to(original)
        link = folder / new_uuid()
        link.symlink_to(good.directory, target_is_directory=True)
        lowercase = folder / new_uuid().lower()
        lowercase.mkdir()
        replace(good.manifest, id=lowercase.name.upper()).write(lowercase)

        assert [item.id for item in library.items()] == [good.manifest.id]
        assert len(library.diagnostics) == len(invalid)
        for path in invalid.values():
            assert any(path.name in message for message in library.diagnostics)
            with pytest.raises(LocalError):
                library.delete(path.name)
            assert path.is_dir()
        for id in (lowercase.name.upper(), link.name):
            with pytest.raises(LocalError):
                library.delete(id)
        assert library.recover() == [w.path.name]
        assert original.read_bytes() == good.manifest_path.read_bytes()


def test_cached_disk_usage_and_per_role_totals(local_home, monkeypatch):
    with closing(Library(local_home)) as library, library.workspace() as w:
        query = library_save(library, w, "query")
        database = library_save(library, w, "db", role=Role.DATABASE)
    with closing(Library(local_home)) as library:
        measured = []
        measure = storage.allocated_bytes

        def library_measure(path):
            if path.is_dir():
                measured.append(path)
            return measure(path)

        monkeypatch.setattr(storage, "allocated_bytes", library_measure)
        cold = library.items(account_disk=False)
        assert [item.bytes for item in cold] == [None, None]
        assert not library.totals(cold)["database"]["accounted"] and not measured
        library.rename(query.manifest.id, "renamed")
        assert measured == [query.directory]
        usage = library.totals(library.items(False))
        assert usage["query"] == {"count": 1, "bytes": measure(query.directory), "accounted": True}
        assert usage["database"] == {"count": 1, "bytes": 0, "accounted": False}
        measured.clear()
        (database.directory / "extra").write_bytes(os.urandom(8192))
        assert library.collision("db", Role.DATABASE) and not measured
        usage = library.totals(library.items(account_disk=True))
        assert measured == [query.directory, database.directory]
        assert usage["database"]["bytes"] == measure(database.directory)
        library.delete(query.manifest.id)
        assert library.totals(library.items(False))["query"] == {
            "count": 0,
            "bytes": 0,
            "accounted": True,
        }


def test_concurrent_publish_has_one_winner(library_open):
    library = library_open
    with library.workspace() as w:
        datasets = [library_stage(w), library_stage(w)]

        def library_publish(dataset):
            try:
                return library.publish(dataset, SaveRequest("same"), Cancellation()).manifest.id
            except NameConflict:
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(library_publish, datasets))
        assert results.count(None) == 1
        assert [item.id for item in library.items(False)] == [next(id for id in results if id)]


def test_publish_refuses_foreign_dataset(library_open, tmp_path):
    with storage.Workspace(tmp_path / "other") as foreign:
        staged = library_stage(foreign)
        original = Manifest.read(staged.directory)
        with pytest.raises(LocalError, match="owned Local workspace"):
            library_open.publish(staged, SaveRequest("item"), Cancellation())
        assert staged.fasta.exists() and Manifest.read(staged.directory) == original


def test_duplicate_identifier_across_roles_is_preserved(library_open):
    library = library_open
    with library.workspace() as w:
        original = library_save(library, w, "query")
        id = original.manifest.id
        duplicate = library.root / Role.DATABASE.folder / id
        duplicate.mkdir()
        replace(original.manifest, role=Role.DATABASE).write(duplicate)
        assert library.items(False) == []
        assert len(library.diagnostics) == 2
        with pytest.raises(LocalError):
            library.delete(id)
        assert duplicate.exists() and original.fasta.exists()
