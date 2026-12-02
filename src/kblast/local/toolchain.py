"""Locating and probing the installed BLAST+ suite.

Ports ``reference ProcessRunner.swift:83-164`` (tool names, flag support, resolved
task, candidate folders, detection) and extends it with the suite's shared-Resources
binding. Kblast never installs, downloads, registers or adopts BLAST+, and never writes the
shared Resources library.

Eight executables are required, all in one folder and all reporting one version:
``TOOLS``. ``blastdbcmd`` is probed for verification work; sequence export reads canonical
FASTA instead. The floor is ``MINIMUM_VERSION``; ``QUALIFIED_VERSION`` is the only version
labelled qualified, and other versions at or above the floor run but are labelled "not
qualified".

Nothing in this module runs at launch except ``resolve_source``, which touches no
executable. Probes (``Toolchain.detect``: ``-version`` and ``-help`` per tool, supervised,
``PROBE_TIMEOUT`` seconds each) run on the first opening of the Local tab, on Check again
and after a folder or source change.
"""

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kbiosuite import resource_client

from .models import (
    SETTING_FLAGS,
    Cancellation,
    LocalError,
    Preferences,
    Program,
    ToolchainSourceKind,
    ToolchainState,
)
from .process import SUPERVISOR_MISSING, CommandRunner
from .workspace import Workspace, read_text

# Probe order: the five programs, then the three ancillary tools.
TOOLS = (*(program.value for program in Program), "makeblastdb", "blast_formatter", "blastdbcmd")
MINIMUM_VERSION = (2, 15, 0)
MINIMUM_TEXT = ".".join(map(str, MINIMUM_VERSION))
QUALIFIED_VERSION = "2.17.0+"
PROBE_TIMEOUT = 6.0
HELP_LIMIT = 200_000  # bytes of ``-help`` output kept per tool
# Searched after the ``PATH`` entries, in this order.
DISCOVERY_DIRECTORIES = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/local/ncbi/blast/bin")
# Shared-Resources binding: consumer record, role, and the generation entrypoint it binds.
CONSUMER = "kblast"
CONSUMER_ROLE = "blast"
CONSUMER_ENTRYPOINT = "root"
TOOL_DIRECTORY = "bin"  # tools are ``<generation root>/bin/<tool>``
RESOURCE_PREFIX = "blast@"  # the only kind of generation the binding may name
NOT_FOUND = "BLAST+ was not found. Choose its bin folder."
# What a malformed record, catalog or manifest raises from the read-only protocol client.
SHARED_FAILURES = (OSError, KeyError, TypeError, ValueError, AttributeError)
CPU_ARM64 = 0x0100000C  # Mach-O cputype
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?\+?")
# Successful probes by file identity ``(path, size, mtime_ns, ctime_ns)``: the first
# ``-version`` line, the ``-help`` text (programs only) and whether the file has an arm64
# slice. Failures are never cached, so Check again always retries them.
_PROBES: dict[tuple[str, int, int, int], tuple[str, str, bool]] = {}


@dataclass(frozen=True)
class ToolchainSource:
    """Where BLAST+ should come from, decided without running anything.

    ``folder`` is the directory expected to hold the eight tools, or ``None`` when the
    source could not be resolved. ``detail`` is the line shown in Settings, for example
    ``Shared Resources: kblast → blast@2.17.0+:0123456789abcdef``, ``Folder: /opt/blast/bin``
    or ``Found on PATH: /opt/homebrew/bin``. ``problem`` is a user-facing sentence when the
    chosen source cannot be used (the next source is never tried in its place).
    """

    kind: ToolchainSourceKind
    folder: Path | None = None
    detail: str = ""
    problem: str | None = None
    resource: str | None = None  # bound generation id for a shared source


def _is_executable(path: Path) -> bool:
    try:
        status = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(status.st_mode) and status.st_size > 0 and os.access(path, os.X_OK)


def _record_path(resources_root: Path | None) -> Path:
    root = resources_root or os.environ.get("KBIOSUITE_RESOURCES")
    root = Path(root).expanduser() if root else resource_client.resource_root()
    return root / "consumers" / f"{CONSUMER}.json"


def shared_record_exists(resources_root: Path | None = None) -> bool:
    """True when ``<resources>/consumers/kblast.json`` exists. ``resources_root`` defaults to
    ``kbiosuite.resource_client.resource_root()`` (the ``KBIOSUITE_RESOURCES`` override).
    Not in the reference, which has no shared-Resources source. A record that cannot be
    examined (an unreadable folder) counts as existing, so it is reported instead of being
    skipped in favour of another BLAST+."""
    record = _record_path(resources_root)
    try:
        os.lstat(record)
    except FileNotFoundError:
        # An unmounted root or consumers directory may still have a binding.
        return any(path.is_symlink() and not path.is_dir() for path in record.parents[:2])
    except OSError:
        return True
    return True


def _shared_source(resources_root: Path | None) -> ToolchainSource:
    """The ``kblast`` record's BLAST+ folder, or the reason it cannot be used. Reads the
    record, the catalog and one manifest and stats the generation's files; runs nothing."""
    root = _record_path(resources_root).parents[1]
    identity = None

    def failed(reason: str) -> ToolchainSource:
        return ToolchainSource(
            ToolchainSourceKind.SHARED,
            detail=f"Shared Resources: {CONSUMER} → {identity or 'unresolved'}",
            problem=(
                f"The shared Resources record for Kblast (consumers/{CONSUMER}.json) cannot be "
                f"used: {reason}. From a KBioSuite source checkout, register a working record with "
                f"`uv run --locked --offline kbiosuite resources register {CONSUMER} PINS.json`. "
                "In Settings, you can also choose a BLAST+ folder or select "
                "“Search PATH and standard folders”."
            ),
            resource=identity,
        )

    try:
        binding = resource_client.consumer(CONSUMER, root)["bindings"][CONSUMER_ROLE]
        identity, entrypoint = binding["resource"], binding["entrypoint"]
    except SHARED_FAILURES as exc:
        if isinstance(exc, KeyError):
            return failed(f"it has no complete {CONSUMER_ROLE!r} binding")
        return failed(f"it is unreadable ({exc})")
    if not isinstance(identity, str) or not identity.startswith(RESOURCE_PREFIX):
        identity = identity if isinstance(identity, str) else None
        return failed(f"its {CONSUMER_ROLE!r} binding must name a {RESOURCE_PREFIX}… generation")
    if entrypoint != CONSUMER_ENTRYPOINT:
        return failed(
            f"its {CONSUMER_ROLE!r} binding must use the {CONSUMER_ENTRYPOINT!r} entrypoint"
        )
    try:
        # Identity, fingerprint, and presence and size of every file of the generation.
        directory = resource_client.resolve(identity, root=root)
        manifest = resource_client.read_json(directory / "resource.json")
        entry = manifest["entrypoints"][CONSUMER_ENTRYPOINT]
        if resource_client.contained(directory, entry) != directory:
            return failed(f"{identity}'s root entrypoint must refer to the generation directory")
        folder = directory / TOOL_DIRECTORY
        files = manifest["files"]
        for tool in TOOLS:
            key = f"{TOOL_DIRECTORY}/{tool}"
            if key not in files:
                return failed(f"{identity} does not contain {key}")
            if files[key].get("executable") is not True or not _is_executable(folder / tool):
                return failed(f"{key} of {identity} is not executable")
    except SHARED_FAILURES as exc:
        if isinstance(exc, KeyError):
            return failed(f"{identity} is not a complete generation of this library ({exc})")
        return failed(str(exc))
    return ToolchainSource(
        ToolchainSourceKind.SHARED,
        folder,
        f"Shared Resources: {CONSUMER} → {identity}",
        resource=identity,
    )


def _discovered_source(environ: Mapping[str, str]) -> ToolchainSource:
    seen: set[str] = set()
    on_path = [entry for entry in environ.get("PATH", "").split(":") if entry]
    for found, entries in (("Found on PATH: ", on_path), ("Found in ", DISCOVERY_DIRECTORIES)):
        for entry in entries:
            if not os.path.isabs(entry):
                continue  # relative to a working directory Kblast does not choose
            folder = os.path.realpath(entry)
            if folder in seen:
                continue
            seen.add(folder)
            if all(_is_executable(Path(folder) / tool) for tool in TOOLS):
                return ToolchainSource(
                    ToolchainSourceKind.DISCOVERED, Path(folder), found + folder
                )
    return ToolchainSource(ToolchainSourceKind.NONE)


def resolve_source(
    preferences: Preferences,
    resources_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ToolchainSource:
    """Choose the BLAST+ source. Cheap and side-effect free: no process, no network, no
    write. Extends the reference's candidate search
    (``reference ProcessRunner.swift:114-126``; app target ``AppModel.swift:90-102``)
    with the configured-folder and shared-Resources rules.

    Precedence:

    1. ``preferences.blast_folder`` set: ``configured`` with exactly that folder. A folder
       that is missing or not a directory sets ``problem``; there is no fallback.
    2. Else, when ``preferences.use_shared_resources`` and the ``kblast`` consumer record
       exists: ``shared``. The record must bind role ``blast`` to entrypoint ``root`` of a
       generation that resolves through ``kbiosuite.resource_client`` (identity, fingerprint
       and file sizes), and that generation's file map must list ``bin/<tool>`` for every
       tool in ``TOOLS``; the folder is ``<root>/bin``. Any failure sets ``problem`` (naming
       the record and what to fix) and leaves ``folder`` ``None``; discovery is not tried.
    3. Else discovery: each ``PATH`` entry of ``environ`` (default ``os.environ``), then
       ``DISCOVERY_DIRECTORIES``, symlinks resolved and duplicates dropped; the first folder
       that holds all eight tools as executable files is ``discovered``. None gives kind
       ``none`` with ``folder`` ``None``.
    """
    if preferences.blast_folder:
        folder = Path(preferences.blast_folder)
        problem = None
        if not folder.is_dir():
            problem = (
                f"The chosen BLAST+ folder is not available: {folder}. "
                "Choose another folder in Settings."
            )
        return ToolchainSource(
            ToolchainSourceKind.CONFIGURED, folder, f"Folder: {folder}", problem
        )
    if preferences.use_shared_resources and shared_record_exists(resources_root):
        return _shared_source(resources_root)
    return _discovered_source(os.environ if environ is None else environ)


def _identity(path: Path) -> tuple[str, int, int, int]:
    status = path.stat()
    return str(path), status.st_size, status.st_mtime_ns, status.st_ctime_ns


def has_arm64_slice(path: Path) -> bool:
    """True for a thin arm64 Mach-O file or a universal one with an arm64 slice. Reads the
    file header only."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    if head[:4] == b"\xcf\xfa\xed\xfe":  # 64-bit, little-endian
        return int.from_bytes(head[4:8], "little") == CPU_ARM64
    if head[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):  # universal, 32- or 64-bit table
        size = 20 if head[3] == 0xBE else 32
        count = min(int.from_bytes(head[4:8], "big"), (len(head) - 8) // size)
        return any(
            int.from_bytes(head[8 + i * size : 12 + i * size], "big") == CPU_ARM64
            for i in range(count)
        )
    return False


def version_number(token: str | None) -> tuple[int, int, int] | None:
    """Parse a dotted version optionally ending in '+', or return ``None``."""
    match = _VERSION.fullmatch(token or "")
    if match:
        try:
            return tuple(int(part or 0) for part in match.groups())
        except ValueError:  # an excessively long integer in tool output
            pass
    return None


def _token(line: str) -> str:
    """Last space-separated token of a ``-version`` line: the version, as ``2.17.0+``."""
    return ([token for token in line.split(" ") if token] or [""])[-1]


def _output(
    runner: CommandRunner,
    path: Path,
    option: str,
    workspace: Workspace,
    cancel: Cancellation,
    limit: int = 16_384,
) -> str:
    result = runner.run(path, [option], workspace=workspace, cancel=cancel, timeout=PROBE_TIMEOUT)
    text = read_text(result.stdout, limit)
    for captured in (result.stdout, result.stderr):
        captured.unlink(missing_ok=True)  # thirteen probes would otherwise leave 26 files
    return text


def clear_probe_cache() -> None:
    """Forget every cached probe; the next ``Toolchain.detect`` runs each tool again."""
    _PROBES.clear()


@dataclass
class Toolchain:
    """The probed suite. ``paths`` and ``help`` hold only the usable tools (``help`` only
    the five programs among them); ``versions`` holds every tool that reported a version,
    including one rejected for a mixed or too-old version; every tool that is not usable has
    a sentence in ``problems``. ``native`` is true when every tool has an arm64 slice."""

    source: ToolchainSource
    folder: Path | None = None
    paths: dict[str, Path] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)  # first ``-version`` line
    help: dict[str, str] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    native: bool = False

    @classmethod
    def detect(
        cls,
        source: ToolchainSource,
        runner: CommandRunner,
        workspace: Workspace,
        cancel: Cancellation,
    ) -> Toolchain:
        """Probe every tool of ``source`` (``reference ProcessRunner.swift:127-163``).

        Without a usable folder every tool gets ``source.problem`` (or the not-found
        sentence). Per tool, in ``TOOLS`` order with ``cancel`` checked before each: resolve
        ``folder/<tool>`` through symlinks and require an executable file ("<tool> is
        missing or not executable in the selected BLAST+ folder."); run ``-version`` and
        take the first output line, whose last space-separated token must contain a dot
        ("<tool> did not report a BLAST+ version."); that token must equal the first token
        seen in this probe ("<tool> is version X, but this suite contains Y. Choose one
        compatible BLAST+ installation.") and must not be below ``MINIMUM_VERSION``; for
        the five programs run ``-help`` and keep ``HELP_LIMIT`` bytes. A tool's
        ``LocalError`` (which is also how a probe that timed out or was killed arrives)
        becomes its ``problems`` entry and the probe continues; ``Cancelled`` propagates.

        Every probe runs through ``runner``, so it is supervised, sandboxed and cancellable.
        A successful probe is remembered by file identity and not repeated while the file is
        unchanged.
        """
        tools = cls(source=source, folder=source.folder)
        cancel.check()
        if source.folder is None or source.problem:
            tools.problems = dict.fromkeys(TOOLS, source.problem or NOT_FOUND)
            return tools
        if not runner.available:
            tools.problems = dict.fromkeys(TOOLS, SUPERVISOR_MISSING)
            return tools
        programs = {program.value for program in Program}
        baseline, native = None, True
        for name in TOOLS:
            cancel.check()
            path = Path(os.path.realpath(source.folder / name))
            if not _is_executable(path):
                tools.problems[name] = (
                    f"{name} is missing or not executable in the selected BLAST+ folder."
                )
                continue
            try:
                identity = _identity(path)
                probe = _PROBES.get(identity)
                first = probe[0] if probe else _output(runner, path, "-version", workspace, cancel)
                first = next((line for line in first.split("\n") if line), "")
                number = _token(first)
                parsed = version_number(number)
                if parsed is None:
                    raise LocalError(f"{name} did not report a BLAST+ version.")
                tools.versions[name] = first
                if baseline is not None and baseline != number:
                    raise LocalError(
                        f"{name} is version {number}, but this suite contains {baseline}. "
                        "Choose one compatible BLAST+ installation."
                    )
                baseline = number
                if parsed < MINIMUM_VERSION:
                    raise LocalError(
                        f"{name} is version {number}, but Kblast needs BLAST+ {MINIMUM_TEXT} "
                        "or later. Choose a newer BLAST+ installation."
                    )
                if probe is None:
                    text = ""
                    if name in programs:
                        text = _output(runner, path, "-help", workspace, cancel, HELP_LIMIT)
                    probe = _PROBES[identity] = (first, text, has_arm64_slice(path))
            except OSError as exc:
                tools.problems[name] = f"{name} cannot be read: {exc.strerror or exc}."
                continue
            except LocalError as exc:
                tools.problems[name] = exc.message
                continue
            tools.paths[name] = path
            native = native and probe[2]
            if name in programs:
                tools.help[name] = probe[1]
        tools.native = native and len(tools.paths) == len(TOOLS)
        return tools

    def executable(self, name: str) -> Path:
        """Path of a usable tool, else ``LocalError`` with that tool's problem or "<name> is
        unavailable. Select a working BLAST+ folder in Settings."
        (``reference ProcessRunner.swift:91-97``)."""
        if name not in self.paths:
            raise LocalError(
                self.problems.get(name)
                or f"{name} is unavailable. Select a working BLAST+ folder in Settings."
            )
        return self.paths[name]

    def supports(self, flag: str, program: Program) -> bool:
        """True when the program's help text contains `` -<flag> `` or `` -<flag>`` followed
        by a newline (``reference ProcessRunner.swift:98-101``)."""
        text = self.help.get(program.value, "")
        return f" -{flag} " in text or f" -{flag}\n" in text

    def supported(self, program: Program) -> frozenset[str]:
        """The members of ``models.SETTING_FLAGS`` that ``supports`` accepts for ``program``;
        the set passed to ``SearchSettings.arguments``. Not in the reference, which passes
        the whole toolchain to the settings instead."""
        return frozenset(flag for flag in SETTING_FLAGS if self.supports(flag, program))

    def resolved_task(self, program: Program) -> str:
        """The installed default task: in the help text, the first line starting with
        `` -task `` is followed within eight lines by ``Default = <task>`` (surrounding
        spaces, backquotes and apostrophes removed); otherwise the program name
        (``reference ProcessRunner.swift:102-113``)."""
        lines = self.help.get(program.value, "").split("\n")
        start = next((i for i, line in enumerate(lines) if line.startswith(" -task ")), None)
        if start is not None:
            for line in lines[start + 1 : start + 9]:
                _, found, task = line.partition("Default = ")
                if found:
                    return task.strip(" `'")
        return program.value

    @property
    def version(self) -> str | None:
        """The common version token, for example ``2.17.0+``; ``None`` before any tool
        answered (the probe's baseline, ``reference ProcessRunner.swift:141-152``)."""
        for name in TOOLS:
            if name in self.versions:
                return _token(self.versions[name])
        return None

    @property
    def below_minimum(self) -> bool:
        """True when ``version`` parses below ``MINIMUM_VERSION``. Not in the reference,
        which has no version floor."""
        return (version_number(self.version) or MINIMUM_VERSION) < MINIMUM_VERSION

    @property
    def qualified(self) -> bool:
        """True only for ``QUALIFIED_VERSION`` with all eight tools usable and native
        (arm64). Not in the reference."""
        ready = self.state is ToolchainState.READY
        return ready and self.native and self.version == QUALIFIED_VERSION

    @property
    def state(self) -> ToolchainState:
        """``ready`` when all eight tools answered with one version at or above the floor;
        ``missing`` when the source has no folder and no problem of its own; otherwise
        ``problem``. (``unchecked`` and ``checking`` are session states.) Not in the
        reference, which enables Run per program (app target ``SearchViews.swift:100-102``)."""
        if len(self.paths) == len(TOOLS) and not self.problems and not self.below_minimum:
            return ToolchainState.READY
        if self.source.folder is None and not self.source.problem:
            return ToolchainState.MISSING
        return ToolchainState.PROBLEM

    @property
    def message(self) -> str | None:
        """One sentence for the status chip and setup card when not ready: the source
        problem, the not-found sentence, the version-floor sentence, or a count such as
        "7 of 8 BLAST+ tools are usable." followed by the first tool problem (app target
        ``AppModel.swift:156-160`` shows only a count)."""
        if self.state is ToolchainState.READY:
            return None
        if self.source.problem:
            return self.source.problem
        if self.source.folder is None:
            return NOT_FOUND
        if self.below_minimum:
            return (
                f"BLAST+ {self.version} is older than {MINIMUM_TEXT}, the oldest version Kblast "
                "supports. Choose a newer BLAST+ installation."
            )
        first = next((self.problems[name] for name in TOOLS if name in self.problems), "")
        return f"{len(self.paths)} of {len(TOOLS)} BLAST+ tools are usable. {first}".rstrip()

    def to_json(
        self, shared_available: bool | None = None, state: ToolchainState | None = None
    ) -> dict[str, Any]:
        """The ``toolchain`` member of the status snapshot except ``state`` transitions owned
        by the session; shape in ``kblast.local.routes``. Not in the reference.
        ``shared_available`` defaults to ``shared_record_exists()`` for the default
        Resources root; a session with another root passes its own answer. ``state`` lets
        the session report ``unchecked`` or ``checking`` for a suite that has not been probed
        (``Toolchain(source)``); ``message`` is then null, as nothing is known to be wrong."""
        if shared_available is None:
            shared_available = shared_record_exists()
        pending = state in (ToolchainState.UNCHECKED, ToolchainState.CHECKING)
        return {
            "state": (state or self.state).value,
            "source": self.source.kind.value,
            "detail": self.source.detail,
            "folder": None if self.folder is None else str(self.folder),
            "resource": self.source.resource,
            "version": self.version,
            "qualified": self.qualified,
            "message": None if pending else self.message,
            "shared_available": shared_available,
            "tools": {
                name: {
                    "path": str(self.paths[name]) if name in self.paths else None,
                    "version": self.versions.get(name),
                    "problem": self.problems.get(name),
                }
                for name in TOOLS
            },
            "supported": {
                program.value: [f for f in SETTING_FLAGS if self.supports(f, program)]
                for program in Program
            },
            "tasks": {
                program.value: (
                    self.resolved_task(program)
                    if program.value in self.help
                    else program.default_task
                )
                for program in Program
            },
        }
