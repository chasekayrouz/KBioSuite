"""The persistent Local Library: saved queries and saved databases.

Ports ``reference Storage.swift:135-357``. Layout below the Local root
(``~/Library/Application Support/KBioSuite/Kblast/Local`` unless ``KBLAST_LOCAL_HOME`` or
``--local-dir`` says otherwise)::

    .instance.lock            exclusive lock of the one process using this root
    preferences.json          models.Preferences
    Saved Queries/<UUID>/     manifest.json, sequences.fa, sequences.sqlite
    Saved Databases/<UUID>/   the same plus db.* and annotations/source-<n>.gbk.gz
    Staging/<UUID>/           workspaces of create, replace, rebuild and delete
    Jobs/<UUID>/              workspaces of searches and probes

Item directories are named by the manifest id; user-entered names never become paths.
Everything is on one volume because publication is a rename. A saved item is published
whole or not at all, and a replaced or rebuilt item is exchanged atomically.

The Library starts empty. Nothing here reads, converts or adopts another application's data.
"""

import contextlib
import fcntl
import os
import re
import stat
import threading
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import workspace as storage
from .models import (
    ANNOTATIONS_NAME,
    FASTA_NAME,
    INDEX_NAME,
    INSTANCE_LOCK_NAME,
    JOBS,
    MANIFEST_NAME,
    OWNER_MARKER,
    OWNER_NAME,
    PREFERENCES_NAME,
    STAGING,
    Cancellation,
    Dataset,
    ItemInUse,
    LocalError,
    Manifest,
    NameConflict,
    NotFound,
    Preferences,
    Role,
    SaveRequest,
    is_single_line,
    is_uuid,
    new_uuid,
    utc_now,
)
from .textrules import trim_whitespace_and_newlines
from .workspace import Workspace

DELETED_NAME = "deleted-item"
REBUILD_NAME = "rebuild"
REBUILD_SOURCES = (FASTA_NAME, INDEX_NAME, ANNOTATIONS_NAME)
ALREADY_OPEN = (
    "This Kblast Local Library is already open in another Kblast window. "
    "Close it before continuing."
)
_MISSING = "Saved item no longer exists. Choose another item."


@dataclass(frozen=True)
class SavedItem:
    """A saved item and its allocated bytes, or None until measured in this session."""

    dataset: Dataset
    bytes: int | None = None

    @property
    def id(self) -> str:
        return self.dataset.manifest.id

    @property
    def manifest(self) -> Manifest:
        return self.dataset.manifest


class Pin:
    """A reference to a saved item held by an operation or current result."""

    def __init__(self, library: Library, id: str):
        self.id = id
        self._library = library
        self._released = False

    def release(self) -> None:
        with self._library._lock:
            if not self._released:
                pins = self._library._pins
                pins[self.id] -= 1
                if not pins[self.id]:
                    del pins[self.id]
                self._released = True

    def __enter__(self) -> Pin:
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    def __del__(self):
        self.release()


def _name(text: str) -> str:
    trimmed = trim_whitespace_and_newlines(text)
    if not trimmed or not is_single_line(trimmed):
        raise LocalError("Enter a nonempty, single-line Library name.")
    return trimmed


def _name_order(item: SavedItem) -> tuple:
    parts = re.split(r"([0-9]+)", Library.normalized_name(item.manifest.name))
    # Compare digit runs by magnitude without an integer conversion or a digit limit.
    for i in range(1, len(parts), 2):
        digits = parts[i].lstrip("0")
        parts[i] = (len(digits), digits)
    return parts, item.id


class PublicationSyncError(LocalError):
    """The rename succeeded, but crash durability could not be confirmed."""

    def __init__(self, item: Dataset, reason: LocalError):
        super().__init__(
            "The saved item is visible, but its Library folder could not be synchronized.",
            details=str(reason),
        )
        self.item = item


class Library:
    """One open Local root. Readers and mutations share a reentrant lock."""

    def __init__(self, root: Path, *, defer_recovery: bool = False):
        self.root = Path(root).resolve()
        self._lock = threading.RLock()
        self._instance = -1
        self._pins: dict[str, int] = {}
        self._bytes: dict[str, int] = {}
        self.diagnostics: tuple[str, ...] = ()
        storage.ensure_directory(self.root)
        flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            self._instance = os.open(self.root / INSTANCE_LOCK_NAME, flags, 0o600)
            if not stat.S_ISREG(os.fstat(self._instance).st_mode):
                raise LocalError("The Local Library lock is not a regular file.")
            fcntl.flock(self._instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for name in (Role.QUERY.folder, Role.DATABASE.folder, STAGING, JOBS):
                storage.ensure_directory(self.root / name)
            self.busy_workspaces: list[str] = []
            self.recovery_diagnostics: list[str] = []
            if not defer_recovery:
                self.recover()
        except BlockingIOError as exc:
            self.close()
            raise LocalError(ALREADY_OPEN) from exc
        except OSError as exc:
            self.close()
            raise LocalError("Cannot open the Local Library.", details=str(exc)) from exc
        except BaseException:
            self.close()
            raise

    @contextlib.contextmanager
    def _access(self) -> Iterator[None]:
        with self._lock:
            if self._instance < 0:
                raise LocalError("This Local Library is closed.")
            yield

    def close(self) -> None:
        with self._lock:
            if self._instance >= 0:
                os.close(self._instance)
                self._instance = -1

    def __del__(self):
        if getattr(self, "_instance", -1) >= 0:
            self.close()

    def workspace(self, staging: bool = False) -> Workspace:
        with self._access():
            return Workspace(self.root / (STAGING if staging else JOBS))

    def recover(self) -> list[str]:
        with self._access():
            diagnostics = []
            busy = Workspace.recover(self.root / STAGING, diagnostics)
            busy.extend(Workspace.recover(self.root / JOBS, diagnostics))
            self.recovery_diagnostics = diagnostics
            self.busy_workspaces = busy
            return busy

    def load_preferences(self) -> Preferences:
        with self._access():
            path = self.root / PREFERENCES_NAME
            if not path.is_file(follow_symlinks=False):
                return Preferences()
            return Preferences.load(self.root)

    def save_preferences(self, preferences: Preferences) -> None:
        with self._access():
            preferences.save(self.root)
            storage.sync(self.root / PREFERENCES_NAME)
            storage.sync(self.root)

    @staticmethod
    def normalized_name(name: str) -> str:
        return unicodedata.normalize("NFC", trim_whitespace_and_newlines(name)).casefold()

    def _folder(self, role: Role) -> Path:
        folder = self.root / role.folder
        if not folder.is_dir(follow_symlinks=False):
            raise LocalError(f"Cannot open the Library folder {role.folder}.")
        return folder

    def _check_other_role(self, id: str, role: Role) -> None:
        # Pins and lookups address a UUID alone, even though names are per role.
        other = Role.QUERY if role is Role.DATABASE else Role.DATABASE
        if os.path.lexists(self._folder(other) / id):
            raise LocalError(f"Saved item identifier occurs in both Library folders: {id}")

    def _read_item(self, path: Path, role: Role) -> Dataset:
        """Read a regular manifest relative to the real UUID directory, even on
        case-insensitive volumes. A missing directory is distinct from a missing manifest."""
        flags = os.O_NOFOLLOW | os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
        invalid = f"Unsupported or inconsistent saved item: {path.name}"
        try:
            fd = os.open(path, flags | os.O_DIRECTORY)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise LocalError(invalid, details=str(exc)) from exc
        try:
            actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
            if os.path.basename(actual) != os.fsencode(path.name):
                raise LocalError(invalid)
            with open(os.open(MANIFEST_NAME, flags, dir_fd=fd), "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise LocalError(invalid)
                manifest = Manifest.decode(handle.read().decode("utf-8"))
            if manifest.id != path.name or manifest.role != role:
                raise LocalError(invalid)
            self._check_other_role(path.name, role)
            _name(manifest.name)
            manifest.template.validate(manifest.molecule)
            return Dataset(path, manifest)
        except (LocalError, OSError, ValueError, RecursionError, OverflowError) as exc:
            raise LocalError(invalid, details=str(exc)) from exc
        finally:
            os.close(fd)

    def items(
        self, account_disk: bool = True, *, cancel: Cancellation | None = None
    ) -> list[SavedItem]:
        """Read manifests, retaining diagnostics for corrupt entries. False uses only cached
        sizes (the listing route); True explicitly refreshes disk usage for all items."""
        with self._access():
            items = []
            diagnostics = []
            for role in Role:
                folder = self._folder(role)
                for path in sorted(folder.iterdir()):
                    if cancel:
                        cancel.check()
                    if not is_uuid(path.name) or path.is_symlink():
                        continue
                    try:
                        dataset = self._read_item(path, role)
                    except (LocalError, OSError) as exc:
                        diagnostics.append(f"{role.folder}/{path.name}: {exc}")
                        continue
                    if account_disk:
                        try:
                            self._bytes[path.name] = (
                                storage.allocated_bytes(path, cancel)
                                if cancel
                                else storage.allocated_bytes(path)
                            )
                        except OSError as exc:
                            self._bytes.pop(path.name, None)
                            diagnostics.append(f"{role.folder}/{path.name}: {exc}")
                    items.append(SavedItem(dataset, self._bytes.get(path.name)))
            self.diagnostics = tuple(diagnostics)
            return sorted(items, key=_name_order)

    @staticmethod
    def totals(items: Sequence[SavedItem]) -> dict[str, dict]:
        """Per-role totals from a single listing, including its accounting completeness."""
        totals = {role.value: {"count": 0, "bytes": 0, "accounted": True} for role in Role}
        for item in items:
            total = totals[item.manifest.role.value]
            total["count"] += 1
            if item.bytes is None:
                total["accounted"] = False
            else:
                total["bytes"] += item.bytes
        return totals

    def dataset(self, id: str) -> Dataset:
        """Resolve an exact identifier by point lookup, without visiting other items."""
        with self._access():
            if is_uuid(id):
                for role in Role:
                    try:
                        return self._read_item(self._folder(role) / id, role)
                    except FileNotFoundError:
                        continue
            raise NotFound(_MISSING)

    def collision(self, name: str, role: Role) -> SavedItem | None:
        key = self.normalized_name(name)
        for item in self.items(account_disk=False):
            if item.manifest.role == role and self.normalized_name(item.manifest.name) == key:
                return item
        return None

    def pin(self, id: str) -> Pin:
        return self.pin_dataset(id)[1]

    def pin_dataset(self, id: str) -> tuple[Dataset, Pin]:
        with self._access():
            return self.dataset(id), self._take_pin(id)

    def _take_pin(self, id: str) -> Pin:
        self._pins[id] = self._pins.get(id, 0) + 1
        return Pin(self, id)

    def in_use(self, id: str) -> bool:
        with self._access():
            return id in self._pins

    def _unused(self, id: str) -> Dataset:
        item = self.dataset(id)
        if self.in_use(id):
            raise ItemInUse(id, item.manifest.name)
        return item

    def _check_name(self, name: str, role: Role, replacing: str | None, message: str = "") -> str:
        trimmed = _name(name)
        other = self.collision(trimmed, role)
        if other and other.id != replacing:
            raise NameConflict(role, other.id, other.manifest.name, self.in_use(other.id), message)
        return trimmed

    def _require_staging(self, path: Path) -> None:
        job = path.parent
        if (
            job.parent not in (self.root / STAGING, self.root / JOBS)
            or not is_uuid(job.name)
            or path.resolve() != path
            or not path.is_dir(follow_symlinks=False)
            or storage.read_text(job / OWNER_NAME, len(OWNER_MARKER) + 1) != OWNER_MARKER
        ):
            raise LocalError("Only a dataset in an owned Local workspace can be published.")

    def publish(
        self,
        staged: Dataset,
        request: SaveRequest,
        cancel: Cancellation,
        checkpoint: Callable[[str], None] | None = None,
    ) -> Dataset:
        """Publish or exchange one complete dataset from a leased workspace."""
        with self._access():
            item = self._commit(staged, request, cancel, checkpoint)
            if request.replacing is not None:
                storage.remove(staged.directory)
                if checkpoint:
                    checkpoint("retired")
            return item

    def publish_and_pin(
        self,
        staged: Dataset,
        request: SaveRequest,
        cancel: Cancellation,
        pins: list[Pin],
        saved: Callable[[Manifest], None] | None,
    ) -> Dataset:
        """Pin at commit and notify the caller of that durable save even if retirement
        fails. The callback runs after releasing the Library lock."""
        item = None
        try:
            with self._access():
                try:
                    item = self._commit(staged, request, cancel)
                except PublicationSyncError as exc:
                    item = exc.item
                    raise
                pins.append(self._take_pin(item.manifest.id))
                if request.replacing is not None:
                    storage.remove(staged.directory)
                return item
        finally:
            if item is not None and saved:
                saved(item.manifest)

    def _commit(
        self,
        staged: Dataset,
        request: SaveRequest,
        cancel: Cancellation,
        checkpoint: Callable[[str], None] | None = None,
    ) -> Dataset:
        """Caller holds the Library lock until the published item and any pin are visible."""
        cancel.check()
        self._require_staging(staged.directory)
        role = staged.manifest.role
        name = self._check_name(request.name, role, request.replacing)
        if request.replacing is not None:
            prior = self._unused(request.replacing)
            if prior.manifest.role != role:
                raise LocalError(
                    "Saved Query and Saved Database roles cannot be replaced across namespaces."
                )
        rebuilding = staged.manifest.id == request.replacing
        manifest = replace(
            staged.manifest, name=name, id=request.replacing or new_uuid(),
            created=staged.manifest.created if rebuilding else utc_now(),
        )
        folder = self._folder(role)
        destination = folder / manifest.id
        self._check_other_role(manifest.id, role)
        manifest.write(staged.directory)
        storage.sync_tree(staged.directory)
        size = storage.allocated_bytes(staged.directory)
        cancel.check()
        if checkpoint:
            checkpoint("prepared")
            cancel.check()
        try:
            if request.replacing is None:
                storage.rename_exclusive(staged.directory, destination)
            else:
                storage.rename_swap(staged.directory, destination)
        except OSError as exc:
            action = "publish" if request.replacing is None else "atomically replace"
            raise LocalError(f"Could not {action} the saved item: {exc.strerror}.") from exc
        self._bytes[manifest.id] = size
        try:
            storage.sync(folder)
        except LocalError as exc:
            raise PublicationSyncError(Dataset(destination, manifest), exc) from exc
        if checkpoint:
            checkpoint("published")
        return Dataset(destination, manifest)

    def rename(self, id: str, name: str) -> None:
        with self._access():
            dataset = self.dataset(id)
            trimmed = self._check_name(
                name,
                dataset.manifest.role,
                id,
                "That Library name is already used. Choose another name.",
            )
            replace(dataset.manifest, name=trimmed).write(dataset.directory)
            self._bytes.pop(id, None)
            storage.sync(dataset.manifest_path)
            storage.sync(dataset.directory)
            self._bytes[id] = storage.allocated_bytes(dataset.directory)

    def delete(self, id: str) -> None:
        with self._access():
            dataset = self._unused(id)
            with self.workspace(staging=True) as workspace:
                storage.rename_exclusive(dataset.directory, workspace.path / DELETED_NAME)
                self._bytes.pop(id, None)
                storage.sync(dataset.directory.parent)

    def rebuild_stage(self, id: str, workspace: Workspace) -> Dataset:
        with self._access():
            item = self._unused(id)
            if item.manifest.role != Role.DATABASE:
                raise LocalError("Only databases can be rebuilt.")
            directory = workspace.path / REBUILD_NAME
            directory.mkdir(mode=0o700)
            for name in REBUILD_SOURCES:
                source = item.directory / name
                if name != ANNOTATIONS_NAME or os.path.lexists(source):
                    storage.copy_tree(source, directory / name)
            return Dataset(directory, item.manifest)

    def stage_and_pin_rebuild(self, id: str, workspace: Workspace) -> tuple[Dataset, Pin]:
        """The build runs outside the Library lock and holds the prior item in place."""
        with self._access():
            staged = self.rebuild_stage(id, workspace)
            return staged, self._take_pin(id)

    def finish_rebuild(self, staged: Dataset, pin: Pin, cancel: Cancellation) -> Dataset:
        with self._access():
            pin.release()
            # Rename is allowed during the build. Keep the current label at publication.
            request = SaveRequest(self.dataset(pin.id).manifest.name, replacing=pin.id)
            return self.publish(staged, request, cancel)
