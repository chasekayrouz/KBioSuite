"""Owned workspaces, lease-based recovery, recorded partial exports, atomic publication and
the file primitives.

Ports the workspace-level tests of ``reference tests StorageTests.swift`` (the Library
tests of that file belong to the Library package) and the export part of the reference's
``reliability`` validation. No BLAST+ and no supervisor are needed.
"""

import ctypes
import errno
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from kblast.local import workspace as storage
from kblast.local.models import (
    LEASE_NAME,
    OWNER_MARKER,
    OWNER_NAME,
    PARTIAL_PREFIX,
    PARTIAL_SUFFIX,
    Cancellation,
    Cancelled,
    LocalError,
    is_uuid,
    new_uuid,
)
from kblast.local.workspace import Workspace, atomic_export

HARNESS = Path(__file__).resolve().parent / "process_harness.py"


def partials(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.endswith(PARTIAL_SUFFIX))


def records(workspace: Workspace) -> list[Path]:
    return sorted(workspace.path.glob("export-*.json"))


def recover_elsewhere(parent: Path) -> list[str]:
    """``Workspace.recover`` run by another process, as the next launch would."""
    finished = subprocess.run(
        [sys.executable, str(HARNESS), "recover", str(parent)], capture_output=True, text=True,
        check=True, timeout=30,
    )
    return json.loads(finished.stdout)


# ------------------------------------------------------------------------- workspaces


def test_workspace_is_a_marked_uuid_directory_with_a_held_lease(local_home):
    parent = local_home / "Jobs"
    workspace = Workspace(parent)
    assert workspace.path.parent == parent and is_uuid(workspace.path.name)
    assert (workspace.path / OWNER_NAME).read_bytes() == OWNER_MARKER.encode()
    assert workspace.lease_path == workspace.path / LEASE_NAME and workspace.lease_path.is_file()
    assert sorted(path.name for path in workspace.path.iterdir()) == [LEASE_NAME, OWNER_NAME]
    for path, mode in ((parent, 0o700), (workspace.path, 0o700), (workspace.lease_path, 0o600),
                       (workspace.path / OWNER_NAME, 0o600)):
        assert stat.S_IMODE(path.stat().st_mode) == mode
    # The lease is shared: a supervisor can join it, nobody can take it exclusively.
    descriptor = os.open(workspace.lease_path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        with pytest.raises(BlockingIOError):
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        workspace.discard()
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(descriptor)
    assert not workspace.path.exists() and parent.is_dir()
    workspace.discard()  # idempotent
    workspace.close()
    with Workspace(parent) as scoped:
        (scoped.path / "scratch").write_text("x")
        assert scoped.path.is_dir()
    assert not scoped.path.exists()


def test_workspace_parent_must_be_a_real_directory(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "Jobs"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(LocalError, match="Unsafe managed directory: Jobs"):
        Workspace(link)
    assert list(target.iterdir()) == []
    blocked = tmp_path / "blocked"
    blocked.mkdir(mode=0o500)
    try:
        with pytest.raises(LocalError):
            Workspace(blocked)
    finally:
        blocked.chmod(0o700)
    assert list(blocked.iterdir()) == []


def test_workspace_uuid_collision_preserves_the_existing_owner(local_home, monkeypatch):
    parent = local_home / "Jobs"
    with Workspace(parent) as original:
        monkeypatch.setattr(storage, "new_uuid", lambda: original.path.name)
        with pytest.raises(LocalError, match="Cannot acquire workspace lease"):
            Workspace(parent)
        assert Workspace.recover(parent) == [original.path.name]
        assert (original.path / OWNER_NAME).read_text() == OWNER_MARKER


def test_recovery_skips_live_lease_unrelated_directories_and_symlinks(local_home):
    # Port of testRecoverySkipsLiveLeaseAndUnrelatedDirectoriesAndSymlinks.
    jobs = local_home / "Jobs"
    workspace = Workspace(jobs)
    path = workspace.path
    assert Workspace.recover(jobs) == [path.name]
    assert recover_elsewhere(jobs) == [path.name] and path.is_dir()
    unrelated = jobs / "do-not-delete"
    unrelated.mkdir()
    outside = local_home / "unrelated-original"
    outside.write_text("original")
    link = jobs / new_uuid()
    link.symlink_to(outside)
    workspace.close()  # what the death of the owning process does
    assert Workspace.recover(jobs) == []
    assert not path.exists()
    assert unrelated.is_dir() and link.is_symlink() and outside.read_text() == "original"


def test_recovery_removes_only_marked_uuid_directories(local_home):
    jobs = local_home / "Staging"
    abandoned = Workspace(jobs)
    (abandoned.path / "import").mkdir()
    (abandoned.path / "import" / "sequences.fa").write_text(">kb1\nMK\n")
    abandoned.close()
    outside = local_home / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    survivors = {}

    def marked(name: str, marker: str = OWNER_MARKER, lease: bool = True) -> Path:
        directory = jobs / name
        directory.mkdir()
        (directory / OWNER_NAME).write_text(marker)
        if lease:
            (directory / LEASE_NAME).touch()
        (directory / "data").write_text("data")
        return directory

    survivors["not a uuid"] = marked("workspace-1")
    survivors["lowercase uuid"] = marked(new_uuid().lower())
    survivors["marker with newline"] = marked(new_uuid(), OWNER_MARKER + "\n")
    survivors["another marker"] = marked(new_uuid(), "Other.workspace.v1")
    survivors["longer marker"] = marked(new_uuid(), OWNER_MARKER + "x")
    unmarked = jobs / new_uuid()
    unmarked.mkdir()
    (unmarked / LEASE_NAME).touch()
    survivors["no marker"] = unmarked
    linked_marker = jobs / new_uuid()
    linked_marker.mkdir()
    (linked_marker / LEASE_NAME).touch()
    (linked_marker / OWNER_NAME).symlink_to(abandoned.path / OWNER_NAME)
    survivors["marker is a link"] = linked_marker
    regular = jobs / new_uuid()
    regular.write_text("a file with a workspace name")
    survivors["a file"] = regular
    link = jobs / new_uuid()
    link.symlink_to(outside, target_is_directory=True)
    survivors["a link"] = link
    # Marked, but its lease cannot be opened: reported busy and left alone.
    no_lease = marked(new_uuid(), lease=False)
    linked_lease = marked(new_uuid(), lease=False)
    (linked_lease / LEASE_NAME).symlink_to(outside / "keep.txt")
    fifo_lease = marked(new_uuid(), lease=False)
    os.mkfifo(fifo_lease / LEASE_NAME)
    # A link inside an abandoned workspace is removed, never followed.
    doomed = marked(new_uuid())
    (doomed / "subject-db").symlink_to(outside, target_is_directory=True)

    alias = local_home / "Jobs alias"
    alias.symlink_to(jobs, target_is_directory=True)
    with pytest.raises(LocalError, match="Could not recover"):
        Workspace.recover(alias)
    assert abandoned.path.exists()
    assert sorted(Workspace.recover(jobs)) == sorted([no_lease.name, linked_lease.name, fifo_lease.name])
    assert not abandoned.path.exists() and not doomed.exists()
    assert no_lease.is_dir() and linked_lease.is_dir()
    for reason, path in survivors.items():
        assert os.path.lexists(path), reason
    assert (outside / "keep.txt").read_text() == "keep"
    assert Workspace.recover(local_home / "absent") == []


def test_recorded_partials_are_removed_only_on_exact_identity(local_home, tmp_path):
    exports = tmp_path / "Exports with space"
    exports.mkdir()
    jobs = local_home / "Jobs"
    workspace = Workspace(jobs)

    def partial(text: str = "partial") -> Path:
        path = exports / f"{PARTIAL_PREFIX}{new_uuid()}{PARTIAL_SUFFIX}"
        path.write_text(text)
        return path

    def record(data) -> Path:
        path = workspace.path / f"export-{new_uuid()}.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    owned = partial()
    workspace.record_partial(owned)
    (recorded,) = records(workspace)
    status = os.lstat(owned)
    assert json.loads(recorded.read_text()) == {
        "path": str(owned), "device": status.st_dev, "inode": status.st_ino,
    }
    # Rewritten in place: still the recorded file.
    rewritten = partial()
    workspace.record_partial(rewritten)
    with open(rewritten, "w") as handle:
        handle.write("rewritten in place")
    # Replaced by another file at the same path: no longer Kblast's.
    substituted = partial()
    workspace.record_partial(substituted)
    substituted.unlink()
    substituted.write_text("someone else's file")
    # Replaced by a link to a user's file.
    user_file = exports / "user-data.csv"
    user_file.write_text("user data")
    linked = partial()
    workspace.record_partial(linked)
    linked.unlink()
    linked.symlink_to(user_file)
    # Replaced by a directory.
    directory = partial()
    workspace.record_partial(directory)
    directory.unlink()
    directory.mkdir()
    # Records that name something Kblast did not create are ignored.
    completed = exports / "completed.csv"
    completed.write_text("completed export")
    status = os.lstat(completed)
    identity = {"device": status.st_dev, "inode": status.st_ino}
    record({"path": str(completed), **identity})
    record({"path": completed.name, **identity})
    stray = partial("recorded with the wrong identity")
    record({"path": str(stray), "device": status.st_dev, "inode": os.lstat(stray).st_ino + 1})
    record({"path": str(stray), "device": True, "inode": str(os.lstat(stray).st_ino)})
    record({"path": str(stray) + "\x00.partial", **identity})
    record("not json")
    record([str(stray)])
    record({"path": str(stray)})
    # A record that is itself a link is not read.
    genuine = partial("named by a linked record")
    outside_record = tmp_path / "record.json"
    status = os.lstat(genuine)
    outside_record.write_text(
        json.dumps({"path": str(genuine), "device": status.st_dev, "inode": status.st_ino})
    )
    (workspace.path / f"export-{new_uuid()}.json").symlink_to(outside_record)

    workspace.close()
    assert Workspace.recover(jobs) == []
    assert not workspace.path.exists()
    assert not owned.exists() and not rewritten.exists()
    assert substituted.read_text() == "someone else's file"
    assert linked.is_symlink() and user_file.read_text() == "user data"
    assert directory.is_dir() and stray.exists() and genuine.exists()
    assert completed.read_text() == "completed export" and outside_record.exists()


def test_recovery_never_unlinks_through_a_redirected_export_parent(local_home, tmp_path):
    original = tmp_path / "export folder"
    original.mkdir()
    path = original / f"{PARTIAL_PREFIX}{new_uuid()}{PARTIAL_SUFFIX}"
    path.write_text("retained")
    workspace = Workspace(local_home / "Jobs")
    workspace.record_partial(path)
    workspace.close()
    moved = tmp_path / "moved"
    original.rename(moved)
    original.symlink_to(moved, target_is_directory=True)
    assert Workspace.recover(workspace.path.parent) == []
    assert (moved / path.name).read_text() == "retained"


def test_discard_removes_matching_partials_and_reports_one_it_cannot_remove(local_home, tmp_path):
    exports = tmp_path / "exports"
    exports.mkdir()
    workspace = Workspace(local_home / "Jobs")
    owned = exports / f"{PARTIAL_PREFIX}{new_uuid()}{PARTIAL_SUFFIX}"
    owned.write_text("partial")
    workspace.record_partial(owned)
    with pytest.raises(LocalError, match="Cannot record partial export ownership"):
        workspace.record_partial(exports / "absent")
    exports.chmod(0o500)
    try:
        with pytest.raises(LocalError, match="Could not remove interrupted export .*permissions"):
            workspace.discard()
        assert workspace.path.is_dir() and owned.exists()
    finally:
        exports.chmod(0o700)
    workspace.discard()
    assert not owned.exists() and not workspace.path.exists()


# -------------------------------------------------------------------- atomic export


def test_partial_export_failure_cancellation_and_permission_preserve_destination(
    local_home, tmp_path
):
    # Port of testPartialExportFailureCancellationAndPermissionPreserveDestination.
    with Workspace(local_home / "Jobs") as workspace:
        destination = tmp_path / "existing.csv"
        destination.write_text("original")

        def out_of_space(partial: Path) -> None:
            partial.write_text("incomplete")
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        with pytest.raises(OSError, match="No space left"):
            atomic_export(destination, workspace, Cancellation(), out_of_space)
        assert destination.read_text() == "original" and partials(tmp_path) == []

        token = Cancellation()

        def cancelled(partial: Path) -> None:
            partial.write_text("cancelled")
            token.cancel()

        with pytest.raises(Cancelled):
            atomic_export(destination, workspace, token, cancelled)
        assert destination.read_text() == "original" and partials(tmp_path) == []
        with pytest.raises(Cancelled):
            atomic_export(destination, workspace, token, lambda partial: pytest.fail("ran"))

        denied = tmp_path / "denied"
        denied.mkdir(mode=0o500)
        try:
            with pytest.raises(LocalError, match="Cannot write to the export folder"):
                atomic_export(
                    denied / "out.csv", workspace, Cancellation(),
                    lambda partial: pytest.fail("must fail before the producer"),
                )
        finally:
            denied.chmod(0o700)
        assert list(denied.iterdir()) == []
        with pytest.raises(LocalError, match="Cannot write to the export folder"):
            atomic_export(tmp_path / "absent" / "out.csv", workspace, Cancellation(), cancelled)

        seen = []

        def complete(partial: Path) -> None:
            seen.append(partial)
            assert partial.parent == tmp_path and partial.read_bytes() == b""
            assert partial.name.startswith(PARTIAL_PREFIX) and partial.name.endswith(PARTIAL_SUFFIX)
            assert stat.S_IMODE(partial.stat().st_mode) == 0o600
            # Recorded durably before a single byte is written.
            status = os.lstat(partial)
            assert {"path": str(partial), "device": status.st_dev, "inode": status.st_ino} in [
                json.loads(record.read_text()) for record in records(workspace)
            ]
            assert destination.read_text() == "original" or len(seen) == 2
            with open(partial, "w") as handle:
                handle.write("complete")

        atomic_export(destination, workspace, Cancellation(), complete)
        assert destination.read_text() == "complete" and len(seen) == 1
        assert stat.S_IMODE(destination.stat().st_mode) == 0o600
        assert partials(tmp_path) == [] and not seen[0].exists()
        created = tmp_path / "new export.tsv"
        atomic_export(created, workspace, Cancellation(), complete)
        assert created.read_text() == "complete" and seen[0] != seen[1]
    assert destination.read_text() == "complete" and created.read_text() == "complete"


def test_export_refuses_a_replaced_partial_and_an_unpublishable_destination(local_home, tmp_path):
    with Workspace(local_home / "Jobs") as workspace:
        destination = tmp_path / "existing.csv"
        destination.write_text("original")

        def replaces(partial: Path) -> None:
            other = partial.with_name("other")
            other.write_text("written elsewhere")
            os.replace(other, partial)

        with pytest.raises(LocalError, match="could not be published.*destination was preserved"):
            atomic_export(destination, workspace, Cancellation(), replaces)
        assert destination.read_text() == "original"
        replacement, = partials(tmp_path)
        assert (tmp_path / replacement).read_text() == "written elsewhere"
        (tmp_path / replacement).unlink()

        def links(partial: Path) -> None:
            partial.unlink()
            partial.symlink_to(destination)

        with pytest.raises(LocalError):
            atomic_export(tmp_path / "linked.csv", workspace, Cancellation(), links)
        assert destination.read_text() == "original" and not (tmp_path / "linked.csv").exists()
        link, = partials(tmp_path)
        assert (tmp_path / link).is_symlink()
        (tmp_path / link).unlink()
        # The producer (or another process) may substitute an unrelated directory.
        def directory(partial):
            partial.unlink()
            partial.mkdir()
            (partial / "original").write_text("keep")

        with pytest.raises(LocalError, match="could not be published"):
            atomic_export(destination, workspace, Cancellation(), directory)
        substitute, = partials(tmp_path)
        assert (tmp_path / substitute / "original").read_text() == "keep"
        (tmp_path / substitute).rename(tmp_path / "substituted")
        # A destination that is a non-empty folder cannot be replaced by rename.
        folder = tmp_path / "folder.csv"
        folder.mkdir()
        (folder / "kept").write_text("kept")
        with pytest.raises(LocalError, match="Export could not be published: .*preserved"):
            atomic_export(folder, workspace, Cancellation(), lambda p: p.write_text("x"))
        assert (folder / "kept").read_text() == "kept" and partials(tmp_path) == []
        # The partial is created in the real folder behind a linked one.
        real = tmp_path / "real folder"
        real.mkdir()
        alias = tmp_path / "alias"
        alias.symlink_to(real, target_is_directory=True)
        atomic_export(
            alias / "out.csv", workspace, Cancellation(),
            lambda p: (p.parent == real or pytest.fail("not resolved")) and p.write_text("data"),
        )
        assert (real / "out.csv").read_text() == "data"


def test_a_killed_export_leaves_a_partial_that_recovery_removes(tmp_path):
    # The export step of the reference's reliability validation.
    root = tmp_path / "Application Support" / "Local"
    destination = tmp_path / "completed.csv"
    destination.write_text("previous completed export")
    unrelated = tmp_path / f"{PARTIAL_PREFIX}not-recorded{PARTIAL_SUFFIX}"
    unrelated.write_text("another program's file with a matching name")
    crashed = subprocess.run(
        [sys.executable, str(HARNESS), "crash-export", str(root), str(destination)], check=False,
        timeout=30,
    )
    assert crashed.returncode == -signal.SIGKILL
    left = [name for name in partials(tmp_path) if name != unrelated.name]
    assert len(left) == 1 and (tmp_path / left[0]).read_text() == "incomplete"
    assert destination.read_text() == "previous completed export"
    assert Workspace.recover(root / "Jobs") == []
    assert partials(tmp_path) == [unrelated.name]
    assert destination.read_text() == "previous completed export"
    assert list((root / "Jobs").iterdir()) == []


# ------------------------------------------------------------------- file primitives


def test_exclusive_rename_publishes_once_and_swap_exchanges_atomically(tmp_path):
    staged = tmp_path / "Staging é" / "import"
    staged.mkdir(parents=True)
    (staged / "manifest.json").write_text("new")
    library = tmp_path / "Saved Databases"
    library.mkdir()
    published = library / new_uuid()
    storage.rename_exclusive(staged, published)
    assert not staged.exists() and (published / "manifest.json").read_text() == "new"
    # A second item can never land on a published one.
    second = tmp_path / "second"
    second.mkdir()
    (second / "manifest.json").write_text("second")
    with pytest.raises(FileExistsError) as error:
        storage.rename_exclusive(second, published)
    assert error.value.errno == errno.EEXIST
    assert (second / "manifest.json").read_text() == "second"
    assert (published / "manifest.json").read_text() == "new"
    regular = tmp_path / "file"
    regular.write_text("file")
    with pytest.raises(FileExistsError):
        storage.rename_exclusive(second, regular)
    with pytest.raises(FileNotFoundError):
        storage.rename_exclusive(tmp_path / "absent", library / new_uuid())
    # Replacement: both directories stay complete and merely trade places.
    (second / "db.pin").write_text("index")
    before = (os.lstat(second).st_ino, os.lstat(published).st_ino)
    storage.rename_swap(second, published)
    assert (os.lstat(published).st_ino, os.lstat(second).st_ino) == before
    assert sorted(p.name for p in published.iterdir()) == ["db.pin", "manifest.json"]
    assert (published / "manifest.json").read_text() == "second"
    assert [p.name for p in second.iterdir()] == ["manifest.json"]
    assert (second / "manifest.json").read_text() == "new"
    with pytest.raises(FileNotFoundError) as error:
        storage.rename_swap(second, library / new_uuid())
    assert error.value.errno == errno.ENOENT and error.value.filename == str(second)
    assert (second / "manifest.json").read_text() == "new"
    assert sorted(path.name for path in library.iterdir()) == [published.name]


def test_allocated_bytes_counts_blocks_and_ignores_links(tmp_path):
    item = tmp_path / "item"
    (item / "annotations").mkdir(parents=True)
    small = item / "manifest.json"
    small.write_text("{}")
    large = item / "annotations" / "source-1.gbk.gz"
    large.write_bytes(os.urandom(300_000))
    empty = item / "empty"
    empty.touch()
    for path in (small, large):
        os.sync()
        assert storage.allocated_bytes(path) == os.lstat(path).st_blocks * 512
    assert storage.allocated_bytes(large) >= 300_000
    assert storage.allocated_bytes(empty) == 0
    total = storage.allocated_bytes(item)
    assert total == sum(os.lstat(path).st_blocks * 512 for path in (small, large, empty))
    # A link counts nothing, whether it points at a file, at a folder or back at the item.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(os.urandom(500_000))
    (item / "subject-db").symlink_to(outside, target_is_directory=True)
    (item / "big-link").symlink_to(outside / "big")
    (item / "loop").symlink_to(item, target_is_directory=True)
    (item / "dangling").symlink_to(tmp_path / "absent")
    assert storage.allocated_bytes(item) == total
    assert storage.allocated_bytes(item / "subject-db") == 0
    assert storage.allocated_bytes(tmp_path / "absent") == 0


def test_sync_remove_read_and_json_primitives(tmp_path):
    tree = tmp_path / "tree"
    (tree / "a" / "b").mkdir(parents=True)
    (tree / "a" / "b" / "file").write_text("x")
    (tree / "top").write_text("y")
    storage.sync_tree(tree)
    storage.sync(tree / "top")
    with pytest.raises(LocalError, match="Cannot synchronize absent"):
        storage.sync(tree / "absent")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (tree / "a" / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LocalError, match="A managed item contains a symbolic link."):
        storage.sync_tree(tree)
    with pytest.raises(LocalError, match="Cannot synchronize link"):
        storage.sync(tree / "a" / "link")
    # A FIFO planted in a managed folder must not make the walk wait for a writer.
    (tree / "a" / "link").unlink()
    os.mkfifo(tree / "a" / "pipe")
    with pytest.raises(LocalError, match="contains a special file"):
        storage.sync_tree(tree)
    assert storage.read_text(tree / "a" / "pipe") == ""
    (tree / "a" / "link").symlink_to(outside, target_is_directory=True)

    # Removal unlinks links and never descends through them.
    file_link = tmp_path / "file-link"
    file_link.symlink_to(outside / "keep")
    storage.remove(file_link)
    storage.remove(tree)
    storage.remove(tree)  # missing is fine
    storage.remove(tmp_path / "never-existed")
    assert not os.path.lexists(file_link) and not tree.exists()
    assert (outside / "keep").read_text() == "keep"
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "absent")
    storage.remove(dangling)
    assert not os.path.lexists(dangling)

    text = tmp_path / "text"
    text.write_bytes(b"caf\xc3\xa9 \xff tail")
    assert storage.read_text(text) == "café � tail"
    assert storage.read_text(text, limit=3) == "caf"
    assert storage.read_text(tmp_path / "absent") == "" and storage.read_text(outside) == ""

    target = tmp_path / "preferences é.json"
    storage.write_json(target, {"b": 1, "a": {"z": "é", "y": None}})
    assert target.read_text(encoding="utf-8") == (
        '{\n  "a": {\n    "y": null,\n    "z": "é"\n  },\n  "b": 1\n}\n'
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    inode = target.stat().st_ino
    storage.write_json(target, {"replaced": True})
    assert json.loads(target.read_text()) == {"replaced": True} and target.stat().st_ino != inode
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")] == []
    with pytest.raises(TypeError):
        storage.write_json(target, {"bad": object()})
    assert json.loads(target.read_text()) == {"replaced": True}
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")] == []


@pytest.mark.parametrize("clone", [True, False])
def test_copy_tree_makes_an_independent_copy_and_refuses_links(tmp_path, monkeypatch, clone):
    if not clone:

        class NoClone:
            @staticmethod
            def clonefile(source, destination, flags):
                ctypes.set_errno(errno.ENOTSUP)
                return -1

        monkeypatch.setattr(storage, "_libc", lambda: NoClone)
    item = tmp_path / "Saved Databases" / new_uuid()
    (item / "annotations").mkdir(parents=True)
    (item / "sequences.fa").write_text(">kb1\nMKWA\n")
    (item / "sequences.fa").chmod(0o600)
    (item / "annotations" / "source-1.gbk.gz").write_bytes(os.urandom(70_000))
    rebuild = tmp_path / "Staging" / "rebuild é"
    rebuild.mkdir(parents=True)
    storage.copy_tree(item / "sequences.fa", rebuild / "sequences.fa")
    storage.copy_tree(item / "annotations", rebuild / "annotations")
    assert (rebuild / "sequences.fa").read_text() == ">kb1\nMKWA\n"
    assert stat.S_IMODE((rebuild / "sequences.fa").stat().st_mode) == 0o600
    copied = rebuild / "annotations" / "source-1.gbk.gz"
    assert copied.read_bytes() == (item / "annotations" / "source-1.gbk.gz").read_bytes()
    assert copied.stat().st_ino != (item / "annotations" / "source-1.gbk.gz").stat().st_ino
    # Changing the copy never changes the saved item.
    with open(rebuild / "sequences.fa", "a") as handle:
        handle.write(">kb2\nMK\n")
    assert (item / "sequences.fa").read_text() == ">kb1\nMKWA\n"
    with pytest.raises(LocalError, match="Cannot copy sequences.fa"):
        storage.copy_tree(item / "sequences.fa", rebuild / "sequences.fa")  # never overwrites
    assert (rebuild / "sequences.fa").read_text().endswith(">kb2\nMK\n")
    with pytest.raises(LocalError, match="Cannot copy absent"):
        storage.copy_tree(item / "absent", rebuild / "absent")
    outside = tmp_path / "outside"
    outside.write_text("outside")
    (item / "annotations" / "link").symlink_to(outside)
    with pytest.raises(LocalError, match="Cannot copy link: it is not a regular file or folder"):
        storage.copy_tree(item / "annotations", rebuild / "again")
    assert not (rebuild / "again" / "link").exists()
    link = tmp_path / "top-link"
    link.symlink_to(item / "sequences.fa")
    with pytest.raises(LocalError, match="Cannot copy top-link"):
        storage.copy_tree(link, rebuild / "from-link")
    assert not (rebuild / "from-link").exists()


def test_recovery_keeps_marker_in_readonly_parent(local_home):
    jobs = local_home / "Jobs"
    ws = Workspace(jobs)
    ws.close()
    jobs.chmod(0o555)
    try:
        diagnostics = []
        assert Workspace.recover(jobs, diagnostics) == [ws.path.name]
        assert diagnostics == [
            f"Could not remove workspace “{ws.path}”. The workspace parent is read-only. "
            "Choose Refresh in Library to retry."
        ]
        assert (ws.path / OWNER_NAME).read_text() == OWNER_MARKER
    finally:
        jobs.chmod(0o700)
    assert Workspace.recover(jobs) == [] and not ws.path.exists()


def test_workspace_disappearing_during_recovery_needs_no_retry(local_home, monkeypatch):
    jobs = local_home / "Jobs"
    ws = Workspace(jobs)
    ws.close()

    def vanish(_directory):
        for child in ws.path.iterdir():
            child.unlink()
        ws.path.rmdir()

    monkeypatch.setattr(storage, "_clean_partials", vanish)
    diagnostics = []
    assert Workspace.recover(jobs, diagnostics) == []
    assert diagnostics == [] and not ws.path.exists()
