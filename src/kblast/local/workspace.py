"""Owned temporary workspaces, crash recovery, atomic publication and file primitives.

Ports ``reference Storage.swift:4-133`` (workspace, lease, recorded partial exports,
recovery, atomic export) and ``reference Support.swift:31-108`` (directory, sync,
accounting, removal and bounded text reads), plus the two ``renameatx_np`` publications of
``reference Storage.swift:288-310``.

Ownership is proved by files, never by process ids or names: a workspace is a directory
named by a canonical UUID that holds the exact owner marker and a ``lease`` file. Whoever
uses the workspace holds a shared ``flock`` on the lease: the creating process through the
``Workspace`` object, and each supervised child through the supervisor, which keeps its own
shared lock until the child's process group is gone. Recovery removes a workspace only when
it can take the exclusive lock. Symbolic links are never followed or removed through.
"""

import contextlib
import ctypes
import errno
import fcntl
import functools
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .models import (
    LEASE_NAME,
    OWNER_MARKER,
    OWNER_NAME,
    PARTIAL_PREFIX,
    PARTIAL_RECORD_PREFIX,
    PARTIAL_SUFFIX,
    Cancellation,
    LocalError,
    is_uuid,
    new_uuid,
)

RENAME_SWAP = 0x2  # renameatx_np: exchange source and destination atomically
RENAME_EXCL = 0x4  # renameatx_np: fail when the destination exists
AT_FDCWD = -2
CLONE_NOFOLLOW = 0x1  # clonefile: never clone through a symbolic link
_MARKER = OWNER_MARKER.encode()
_RECORD_SUFFIX = ".json"
_RECORD_LIMIT = 65_536  # bytes read from one partial-export record
_READ = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
_DIRECTORY = _READ | os.O_DIRECTORY
# Darwin rejects combining O_NOFOLLOW and O_NOFOLLOW_ANY.
_CANONICAL_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY | os.O_CLOEXEC


def ensure_directory(path: Path) -> None:
    """Create ``path`` (and parents) owner-only and require a real directory, not a symbolic
    link (``reference Support.swift:33-40``). Existing directories keep their mode."""
    path = Path(path)
    missing = []
    current = path
    while not os.path.lexists(current) and current != current.parent:
        missing.append(current)
        current = current.parent
    try:
        for directory in reversed(missing):
            try:
                os.mkdir(directory, 0o700)
            except FileExistsError:
                pass  # created concurrently; the type check below still applies
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise LocalError(f"Unsafe managed directory: {path.name}", details=str(exc)) from exc
    if not stat.S_ISDIR(mode):
        raise LocalError(f"Unsafe managed directory: {path.name}")


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _cleanup_diagnostic(path: Path, exc: Exception) -> str | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None  # The workspace disappeared while its contents were being removed.
    except OSError:
        pass  # An inaccessible workspace still needs attention.
    reason = _reason(exc) if isinstance(exc, OSError) else str(exc)
    return (
        f"Could not remove workspace “{path}”. {reason.rstrip('.')}. "
        "Choose Refresh in Library to retry."
    )


@contextlib.contextmanager
def _open_fd(path: Path | str, flags: int, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def sync(path: Path) -> None:
    """``fsync`` one file or directory opened with ``O_RDONLY | O_NOFOLLOW``
    (``reference Support.swift:49-59``). Failure raises ``LocalError``."""
    path = Path(path)
    try:
        with _open_fd(path, _READ) as fd:
            os.fsync(fd)
    except OSError as exc:
        raise LocalError(f"Cannot synchronize {path.name}: {_reason(exc)}") from exc


def sync_tree(path: Path) -> None:
    """Sync every file and directory below ``path``, then ``path`` itself, depth first. Any
    symbolic link inside raises ``LocalError("A managed item contains a symbolic link.")``
    (``reference Support.swift:60-71``)."""
    def flush(fd: int) -> None:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            for name in os.listdir(fd):
                with _open_fd(name, _READ, fd) as child:
                    flush(child)
        elif not stat.S_ISREG(mode):
            raise LocalError("A managed item contains a special file.")
        os.fsync(fd)

    try:
        with _open_fd(path, _READ) as root:
            flush(root)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LocalError("A managed item contains a symbolic link.") from exc
        raise LocalError(f"Cannot synchronize {Path(path).name}: {_reason(exc)}") from exc


def remove(path: Path) -> None:
    """Remove a file, a symbolic link (never its target) or a directory tree; a missing path
    is not an error (``reference Support.swift:95-102``). Links inside a tree are
    unlinked, not traversed. Any other failure raises ``LocalError``."""
    path = Path(path)
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            shutil.rmtree(path)  # refuses a link at the top and unlinks links below it
        else:
            os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise LocalError(f"Could not remove {path.name}: {_reason(exc)}", details=str(exc)) from exc


def read_text(path: Path, limit: int = 16_384) -> str:
    """The first ``limit`` bytes decoded as UTF-8 with replacement; an unreadable or missing
    file gives ``""`` (``reference Support.swift:103-107``)."""
    try:
        with _open_fd(path, _READ) as fd:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                with open(fd, "rb", closefd=False) as handle:
                    return handle.read(limit).decode("utf-8", errors="replace")
    except OSError:
        pass
    return ""


def allocated_bytes(path: Path, cancel: Cancellation | None = None) -> int:
    """Allocated size (``st_blocks * 512``) of a file, or the sum over every file below a
    directory; directories themselves count nothing and a symbolic link counts 0 and is not
    followed (``reference Support.swift:81-94``). APFS clones report their full
    allocated size. An entry that vanishes during the walk counts 0; any other failure
    raises ``OSError``."""
    def measure(entry: Path) -> int:
        if cancel:
            cancel.check()
        try:
            status = os.lstat(entry)
            if stat.S_ISLNK(status.st_mode):
                return 0
            if not stat.S_ISDIR(status.st_mode):
                return status.st_blocks * 512
            with os.scandir(entry) as entries:
                return sum(measure(Path(child.path)) for child in entries)
        except FileNotFoundError:
            return 0

    return measure(path)


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as key-sorted JSON, replacing ``path`` atomically
    (``reference Support.swift:41-45``). No sync; callers that need durability call
    ``sync`` on the file and its directory. The file is owner-only; failure raises
    ``OSError``."""
    path = Path(path)
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temporary = path.with_name(f".{path.name}.{new_uuid()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@functools.cache
def _libc() -> ctypes.CDLL:
    library = ctypes.CDLL(None, use_errno=True)
    library.renameatx_np.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    )
    library.renameatx_np.restype = ctypes.c_int
    library.clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    library.clonefile.restype = ctypes.c_int
    return library


def _renameatx(source: Path, destination: Path, flags: int) -> None:
    source, destination = os.fspath(source), os.fspath(destination)
    arguments = (AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(destination), flags)
    if _libc().renameatx_np(*arguments) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), source, None, destination)


def rename_exclusive(source: Path, destination: Path) -> None:
    """Atomically move ``source`` to ``destination``, failing with ``OSError`` (``EEXIST``)
    when the destination exists: ``renameatx_np(AT_FDCWD, source, AT_FDCWD, destination,
    RENAME_EXCL)`` through ``ctypes.CDLL(None, use_errno=True)``
    (``reference Storage.swift:303-308``)."""
    _renameatx(source, destination, RENAME_EXCL)


def rename_swap(source: Path, destination: Path) -> None:
    """Atomically exchange two existing paths (``RENAME_SWAP``). After success the former
    destination lives at ``source``. Raises ``OSError`` on failure with nothing changed
    (``reference Storage.swift:288-296``)."""
    _renameatx(source, destination, RENAME_SWAP)


def _copy_file(source: Path, destination: Path, mode: int) -> None:
    if _libc().clonefile(os.fsencode(source), os.fsencode(destination), CLONE_NOFOLLOW) == 0:
        return
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(code, os.strerror(code), str(destination))
    # Not APFS, another volume or a clone limit: copy the bytes instead.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with (
        open(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as reader,
        open(os.open(destination, flags, stat.S_IMODE(mode) & 0o700), "wb") as writer,
    ):
        shutil.copyfileobj(reader, writer, 1 << 20)


def copy_tree(source: Path, destination: Path) -> None:
    """Copy a file or directory for a rebuild, cloning on APFS when possible
    (``clonefile(2)`` through ctypes, else a byte copy). Symbolic links are refused. The
    reference uses ``FileManager.copyItem`` (``reference Storage.swift:349-354``).

    ``destination`` must not exist; its parent must. Directories are created owner-only and
    files keep their owner permissions. A link or special file anywhere in ``source``, or any
    filesystem failure, raises ``LocalError`` and leaves what was already copied for the
    caller's workspace to discard."""
    source, destination = Path(source), Path(destination)
    try:
        status = os.lstat(source)
        if stat.S_ISREG(status.st_mode):
            _copy_file(source, destination, status.st_mode)
        elif stat.S_ISDIR(status.st_mode):
            os.mkdir(destination, 0o700)
            with os.scandir(source) as entries:
                names = sorted(entry.name for entry in entries)
            for name in names:
                copy_tree(source / name, destination / name)
        else:
            raise LocalError(f"Cannot copy {source.name}: it is not a regular file or folder.")
    except OSError as exc:
        raise LocalError(f"Cannot copy {source.name}: {_reason(exc)}", details=str(exc)) from exc


def _is_marked(directory_fd: int) -> bool:
    """True when ``directory/owner`` is a regular file holding exactly the owner marker."""
    try:
        descriptor = os.open(OWNER_NAME, _READ, dir_fd=directory_fd)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP):
            return False
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        return os.read(descriptor, len(_MARKER) + 1) == _MARKER
    finally:
        os.close(descriptor)


def _unlink_match(parent: int, name: str, device: int, inode: int) -> None:
    try:
        status = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(status.st_mode) and (status.st_dev, status.st_ino) == (device, inode):
            os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def _unlink_recorded(partial: str, device: int, inode: int) -> None:
    """Unlink ``partial`` only while it is still the regular file that was recorded."""
    folder, name = os.path.split(partial)
    if not (
        os.path.isabs(partial)
        and "\0" not in partial
        and ".." not in Path(partial).parts
        and name.startswith(PARTIAL_PREFIX)
        and name.endswith(PARTIAL_SUFFIX)
    ):
        return
    # The name is examined and unlinked relative to one opened folder, so both steps act on
    # the same directory even if a component of the recorded path is replaced meanwhile.
    try:
        parent = os.open(folder, _CANONICAL_DIRECTORY)
        try:
            _unlink_match(parent, name, device, inode)
        finally:
            os.close(parent)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return
        raise LocalError(
            f"Could not remove interrupted export “{partial}”. {_reason(exc)}. "
            "Check folder permissions.",
            details=str(exc),
        ) from exc


def _clean_partials(directory: int) -> None:
    with os.scandir(directory) as entries:
        records = [
            entry.name
            for entry in entries
            if entry.name.startswith(PARTIAL_RECORD_PREFIX)
            and entry.name.endswith(_RECORD_SUFFIX)
            and entry.is_file(follow_symlinks=False)
        ]
    for name in records:
        try:
            with _open_fd(name, _READ, directory) as fd:
                status = os.fstat(fd)
                if not stat.S_ISREG(status.st_mode) or status.st_size > _RECORD_LIMIT:
                    continue
                with open(fd, "rb", closefd=False) as record:
                    data = json.loads(record.read(_RECORD_LIMIT))
            partial, device, inode = data["path"], data["device"], data["inode"]
        except (FileNotFoundError, ValueError, KeyError, TypeError, RecursionError):
            continue
        if isinstance(partial, str) and type(device) is int and type(inode) is int:
            _unlink_recorded(partial, device, inode)


def _retire_workspace(
    parent: int, name: str, lease: int = -1, expected: os.stat_result | None = None
) -> bool:
    """Clean a marked, exclusively locked directory. False means its lease is unavailable."""
    with contextlib.ExitStack() as files:
        try:
            directory = files.enter_context(_open_fd(name, _DIRECTORY, parent))
        except (NotADirectoryError, FileNotFoundError):
            return True
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return True
            raise
        if not _is_marked(directory):
            return True
        try:
            lease_entry = os.stat(LEASE_NAME, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(lease_entry.st_mode):
                raise LocalError("The workspace lease is not a regular file.")
            if expected is not None and not os.path.samestat(expected, lease_entry):
                return True  # discard called again after the original workspace was recovered
            if lease < 0:
                lease = files.enter_context(_open_fd(LEASE_NAME, _READ, directory))
            if not os.path.samestat(lease_entry, os.fstat(lease)):
                return False
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except FileNotFoundError as exc:
            raise LocalError("The workspace lease is missing.") from exc
        # Preserve the ownership marker when the parent no longer permits removal.
        if not os.access(".", os.W_OK | os.X_OK, dir_fd=parent):
            raise PermissionError(errno.EACCES, "The workspace parent is read-only")
        _clean_partials(directory)
        # Anchor all removal to the directory whose marker and lease we inspected.
        with os.scandir(directory) as entries:
            contents = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
        for child, is_directory in contents:
            if child in (LEASE_NAME, OWNER_NAME):
                continue  # keep recovery evidence until every payload file has been removed
            if is_directory:
                shutil.rmtree(child, dir_fd=directory)
            else:
                os.unlink(child, dir_fd=directory)
        os.unlink(OWNER_NAME, dir_fd=directory)
        os.unlink(LEASE_NAME, dir_fd=directory)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if os.path.samestat(os.fstat(directory), current):
            os.rmdir(name, dir_fd=parent)
        return True


class Workspace:
    """A new owned directory ``parent/<UUID>`` with its marker and a held shared lease
    (``reference Storage.swift:10-46``).

    The constructor creates ``parent`` if needed, the workspace directory, the ``lease`` file
    (``O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_CLOEXEC``, 0600) on which it takes
    ``flock(LOCK_SH)``, and then the ``owner`` file containing exactly
    ``models.OWNER_MARKER``. The marker is written last, with the lease already held, so
    recovery never sees a marked workspace it could lock while this one is being created.
    Failure raises ``LocalError("Cannot acquire workspace lease.")``. Usable as a context
    manager that discards on exit.
    """

    path: Path

    def __init__(self, parent: Path):
        parent = Path(parent).absolute()
        ensure_directory(parent)
        self.path = parent / new_uuid()
        self._lease = -1
        self._discarded = False
        try:
            self.path.mkdir(mode=0o700)
        except OSError as exc:
            raise LocalError("Cannot acquire workspace lease.", details=str(exc)) from exc
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            self._lease = os.open(self.lease_path, flags | os.O_RDWR, 0o600)
            fcntl.flock(self._lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with open(os.open(self.path / OWNER_NAME, flags | os.O_WRONLY, 0o600), "wb") as owner:
                owner.write(_MARKER)
            self._lease_identity = os.fstat(self._lease)
        except OSError as exc:
            self.close()
            # Unmarked, so recovery would never remove it: take back what was created.
            with contextlib.suppress(OSError):
                (self.path / OWNER_NAME).unlink(missing_ok=True)
                self.lease_path.unlink(missing_ok=True)
                os.rmdir(self.path)
            raise LocalError("Cannot acquire workspace lease.", details=str(exc)) from exc

    def __del__(self):
        # An object dropped without ``discard`` gives up its lease, as the reference's
        # deinitializer does (``reference Storage.swift:25``); recovery then removes it.
        with contextlib.suppress(Exception):
            self.close()

    @property
    def lease_path(self) -> Path:
        """``path / "lease"``, passed to the supervisor for every child command."""
        return self.path / LEASE_NAME

    def record_partial(self, path: Path) -> None:
        """Durably record an existing partial export file as owned by this workspace: write
        ``export-<UUID>.json`` holding ``{"path", "device", "inode"}`` from ``lstat``, then
        sync the record and the workspace directory
        (``reference Storage.swift:36-46``)."""
        try:
            status = os.lstat(path)
            if not stat.S_ISREG(status.st_mode):
                raise OSError(errno.EINVAL, "partial export is not a regular file")
            self._record_identity(path.parent.resolve(strict=True) / path.name, status)
        except OSError as exc:
            message = "Cannot record partial export ownership."
            raise LocalError(message, details=str(exc)) from exc

    def _record_identity(self, path: Path, status: os.stat_result) -> None:
        record = self.path / f"{PARTIAL_RECORD_PREFIX}{new_uuid()}{_RECORD_SUFFIX}"
        write_json(record, {"path": str(path), "device": status.st_dev, "inode": status.st_ino})
        sync(record)
        sync(self.path)

    def discard(self) -> None:
        """Remove recorded partial exports that still match, remove the directory, release
        the lease. Idempotent. Callers must have waited for every child first."""
        if self._discarded:
            return
        try:
            with _open_fd(self.path.parent, _DIRECTORY) as parent:
                if not _retire_workspace(parent, self.path.name, self._lease, self._lease_identity):
                    raise LocalError("Workspace is still in use.")
        except (LocalError, OSError) as exc:
            if message := _cleanup_diagnostic(self.path, exc):
                raise LocalError(message, details=getattr(exc, "details", None)) from exc
        self._discarded = True
        self.close()

    def close(self) -> None:
        """Release the lease without removing anything; a later ``recover`` then removes the
        workspace. This is what process death does implicitly. Idempotent."""
        descriptor, self._lease = getattr(self, "_lease", -1), -1
        if descriptor >= 0:
            os.close(descriptor)

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, *exc) -> None:
        self.discard()

    @staticmethod
    def clean_partials(directory: Path) -> None:
        """Unlink each recorded partial export of ``directory`` whose record is a regular
        (not linked) ``export-*.json`` file, whose recorded path has a base name starting
        with ``models.PARTIAL_PREFIX`` and ending with ``models.PARTIAL_SUFFIX``, and whose
        current ``lstat`` is a regular file with the recorded device and inode. Anything
        else is left alone. An unlink that fails raises ``LocalError``
        (``reference Storage.swift:47-67``)."""
        try:
            with _open_fd(directory, _DIRECTORY) as fd:
                _clean_partials(fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            message = f"Could not read workspace {Path(directory).name}: {_reason(exc)}"
            raise LocalError(message) from exc

    @staticmethod
    def recover(parent: Path, diagnostics: list[str] | None = None) -> list[str]:
        """Remove abandoned workspaces below ``parent`` and return the names still in use
        (``reference Storage.swift:68-93``).

        Only real directories (not links) whose name is a canonical UUID
        (``models.is_uuid``) and whose ``owner`` file holds exactly the marker are
        considered. One whose lease cannot be opened, or whose exclusive non-blocking lock
        is refused, is reported busy and untouched. Otherwise its recorded partials are
        cleaned and it is removed. Everything else in ``parent`` is ignored; a missing
        ``parent`` has nothing to recover.
        """
        try:
            with _open_fd(parent, _DIRECTORY) as fd:
                busy = []
                for name in sorted(os.listdir(fd)):
                    if not is_uuid(name):
                        continue
                    try:
                        if _retire_workspace(fd, name):
                            continue
                    except (LocalError, OSError) as exc:
                        message = _cleanup_diagnostic(parent / name, exc)
                        if message is None:
                            continue
                        if diagnostics is not None:
                            diagnostics.append(message)
                    busy.append(name)
                return busy
        except FileNotFoundError:
            return []
        except OSError as exc:
            message = f"Could not recover workspaces in “{parent}”. {_reason(exc)}."
            if diagnostics is None:
                raise LocalError(message) from exc
            diagnostics.append(
                message + " Check folder permissions and choose Refresh in Library to retry."
            )
            return []


def atomic_export(
    destination: Path,
    workspace: Workspace,
    cancel: Cancellation,
    producer: Callable[[Path], None],
) -> None:
    """Publish an export so the destination changes only after complete success
    (``reference Storage.swift:96-122``).

    Steps: check ``cancel``; resolve the destination's parent directory; create
    ``<parent>/.Kblast-<UUID>.partial`` with ``O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW |
    O_CLOEXEC`` and 0600 (failure: ``LocalError("Cannot write to the export folder. Check
    permissions and available space.")`` before the producer runs); record it in
    ``workspace``; call ``producer(partial)``, which must write in place (``TextWriter`` or a
    supervised command's ``-out``) and never replace the file; check ``cancel`` again; sync
    the partial; ``rename`` it over ``<parent>/<destination name>``; sync the parent. On any
    failure or cancellation before publication the owned partial is removed and an existing
    destination is untouched. A replacement at the partial's pathname is preserved. A sync
    failure after the rename reports that the export has been published.
    A failed rename raises ``LocalError("Export could not be published: <reason>. The
    existing destination was preserved.")``. A producer that replaced the partial with
    another file fails the same way before the rename, because recovery could no longer
    recognize that file as Kblast's.
    """
    cancel.check()
    destination = Path(destination)
    parent = Path(os.path.realpath(destination.parent))
    partial = parent / f"{PARTIAL_PREFIX}{new_uuid()}{PARTIAL_SUFFIX}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    with contextlib.ExitStack() as files:
        try:
            folder = files.enter_context(_open_fd(parent, _CANONICAL_DIRECTORY))
            # Keep the inode open through publication, even if the producer unlinks its name.
            descriptor = os.open(partial.name, flags, 0o600, dir_fd=folder)
            files.callback(os.close, descriptor)
        except OSError as exc:
            raise LocalError(
                "Cannot write to the export folder. Check permissions and available space.",
                details=str(exc),
            ) from exc
        created = os.fstat(descriptor)
        try:
            try:
                workspace._record_identity(partial, created)
            except OSError as exc:
                raise LocalError(
                    "Cannot record partial export ownership.", details=str(exc)
                ) from exc
            producer(partial)
            cancel.check()
            try:
                os.fsync(descriptor)
                cancel.check()
                written = os.stat(partial.name, dir_fd=folder, follow_symlinks=False)
                if not os.path.samestat(created, written):
                    raise OSError(errno.ESTALE, "the partial export was replaced")
                os.rename(partial.name, destination.name, src_dir_fd=folder, dst_dir_fd=folder)
            except OSError as exc:
                raise LocalError(
                    f"Export could not be published: {_reason(exc)}. "
                    "The existing destination was preserved.", details=str(exc)
                ) from exc
        except BaseException:
            _unlink_match(folder, partial.name, created.st_dev, created.st_ino)
            raise
        try:
            os.fsync(folder)
        except OSError as exc:
            raise LocalError(
                f"The export was published but its folder could not be synchronized: {_reason(exc)}"
            ) from exc
