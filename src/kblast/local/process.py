"""Supervised execution of BLAST+ commands.

Ports ``reference ProcessRunner.swift:3-80``. Every child runs under the
``kblast-supervisor`` helper (``apps/kblast-supervisor/main.c``, a port of
``reference main.c:1-94``), which puts the command in its own process group,
denies it network access, holds the workspace lease until the group is gone and stops the
group (TERM, 750 ms, KILL) as soon as its standard input reaches end of file. Kblast owns the
write end of that pipe, so cancelling, timing out, closing the window and a crash of Kblast
all stop the child. There is no unsupervised fallback: without the helper every Local
operation that needs BLAST+ is refused.

Helper contract::

    kblast-supervisor LEASE STDOUT STDERR [--directory-alias DIR] EXECUTABLE [ARGS...]

Exit status: the command's own status; 130 after cancellation; 128 + N when the command died
from signal N; 64 usage; 71 fork failure; 74 lease, output or alias failure; 77 when the
network sandbox could not be applied; 127 when the executable could not be started.
"""

import os
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import Cancellation, Cancelled, LocalError, new_uuid
from .workspace import Workspace, read_text

SUPERVISOR_NAME = "kblast-supervisor"
SUPERVISOR_ENV = "KBLAST_SUPERVISOR"
# Development helper built by ``scripts/kblast/build-supervisor.py``, relative to the
# checkout root.
DEVELOPMENT_SUPERVISOR = Path("build.noindex") / "dev" / SUPERVISOR_NAME
EXIT_CANCELLED = 130
EXIT_SANDBOX = 77
POLL_SECONDS = 0.01
# Variables copied from Kblast's environment when present. Nothing else is inherited, so an
# NCBI key or contact e-mail in Kblast's environment never reaches a Local child.
INHERITED_ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG")
# Variables always set for the child; ``BLASTDB`` is added per workspace.
FIXED_ENVIRONMENT = {
    "BLAST_USAGE_REPORT": "false",
    "NCBI_DONT_USE_NCBIRC": "1",
    "NCBI_DONT_USE_LOCAL_CONFIG": "1",
    "LC_ALL": "C",
}
SUPERVISOR_MISSING = (
    "Kblast's process supervisor is missing, so Local BLAST operations are disabled. "
    "Reinstall Kblast; in a development checkout run scripts/kblast/build-supervisor.py."
)


@dataclass(frozen=True)
class CommandResult:
    """A finished command: wall-clock seconds and the files holding its output."""

    seconds: float
    stdout: Path
    stderr: Path


def supervisor_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Locate the helper without running it; ``None`` when no candidate is an executable file
    (``reference ProcessRunner.swift:10-15`` looks only beside the executable; the
    environment override mirrors the reference tests' helper variable).

    Frozen applications use only the bundled sibling of the executable. From a checkout,
    an explicit override is binding, otherwise use the development build.
    """
    configured = (os.environ if environ is None else environ).get(SUPERVISOR_ENV)
    if getattr(sys, "frozen", False):
        candidate = Path(sys.executable).with_name(SUPERVISOR_NAME)
    elif configured is not None:
        candidate = Path(configured).absolute()
    else:
        candidate = Path(__file__).resolve().parents[3] / DEVELOPMENT_SUPERVISOR
    return candidate if _is_executable(candidate) else None


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def child_environment(
    workspace: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Allow-listed environment of a supervised child
    (``reference ProcessRunner.swift:34-40``, narrowed from inherit-all):
    ``INHERITED_ENVIRONMENT`` values that exist in ``environ`` (default ``os.environ``),
    ``FIXED_ENVIRONMENT`` and ``BLASTDB`` set to the workspace path."""
    environ = os.environ if environ is None else environ
    inherited = {name: environ[name] for name in INHERITED_ENVIRONMENT if name in environ}
    return {**inherited, **FIXED_ENVIRONMENT, "BLASTDB": str(workspace)}


class CommandRunner:
    """Runs one command at a time under the supervisor. ``supervisor`` defaults to
    ``supervisor_path()`` evaluated at construction."""

    supervisor: Path | None

    def __init__(self, supervisor: Path | None = None):
        """``reference ProcessRunner.swift:9-15``."""
        self.supervisor = (
            Path(supervisor).absolute() if supervisor is not None else supervisor_path()
        )

    @property
    def available(self) -> bool:
        """True when the helper exists and is executable; the test the reference makes
        before every command (``reference ProcessRunner.swift:21-24``)."""
        return self.supervisor is not None and _is_executable(self.supervisor)

    def run(
        self,
        executable: Path,
        args: Sequence[str],
        *,
        workspace: Workspace,
        cancel: Cancellation,
        output: Path | None = None,
        timeout: float | None = None,
        directory_alias: Path | None = None,
    ) -> CommandResult:
        """Run ``executable args...`` to completion
        (``reference ProcessRunner.swift:16-80``).

        - ``cancel`` is checked first; a missing helper raises
          ``LocalError(SUPERVISOR_MISSING)``.
        - Standard output goes to ``output`` or ``workspace.path/stdout-<UUID>``; standard
          error to ``workspace.path/stderr-<UUID>``. Both are files the supervisor opens.
        - The helper is started with ``[supervisor, lease, stdout, stderr,
          ("--directory-alias", alias)?, executable, *args]``, ``stdin`` a pipe owned by this
          process, ``stdout``/``stderr`` discarded, ``cwd`` the workspace,
          ``child_environment(workspace.path)`` and ``close_fds=True``. The helper gets its
          own process group, so a signal aimed at Kblast's group cannot kill it before it
          has stopped the command; it never gets a shell. ``executable`` and
          ``directory_alias`` must be absolute.
        - ``directory_alias`` makes the helper run the command from a private temporary
          directory in which ``data`` links to the given directory; commands then use
          ``data/...`` relative paths (needed by ``makeblastdb``, which splits paths at
          spaces).
        - The loop polls every ``POLL_SECONDS``; on cancellation or after ``timeout`` seconds
          it closes the pipe once and keeps waiting until the helper has exited, so no file
          is touched while a child is alive. Any other exception (an interrupt of the
          calling thread, for example) also closes the pipe and waits before it propagates.
        - Result: ``Cancelled`` when the token is set (also when it was set during a
          timeout) or the supervisor reports cancellation; ``LocalError("<name> did not
          respond within <n> seconds. Check this
          BLAST+ installation.")`` after a timeout; for a nonzero status
          ``LocalError("<name> failed (exit <status>). <text>")`` where ``<text>`` is the
          first 16 KiB of standard error, or when that is empty "macOS may have prevented
          this executable from running. Choose a working BLAST+ installation."; the full
          argument list goes to ``details``. Otherwise a ``CommandResult``.
        """
        cancel.check()
        if not self.available:
            raise LocalError(SUPERVISOR_MISSING)
        executable = Path(executable)
        name, token = executable.name, new_uuid()
        stdout = (
            Path(output).absolute() if output is not None else workspace.path / f"stdout-{token}"
        )
        stderr = workspace.path / f"stderr-{token}"
        command = [str(executable), *(str(argument) for argument in args)]
        alias = [] if directory_alias is None else ["--directory-alias", str(directory_alias)]
        details = shlex.join(command)
        if not executable.is_absolute() or (alias and not Path(alias[1]).is_absolute()):
            raise LocalError(f"{name} cannot be started from a relative path.", details=details)
        start = time.monotonic()
        try:
            helper = subprocess.Popen(
                [str(self.supervisor), str(workspace.lease_path), str(stdout), str(stderr)]
                + alias
                + command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=workspace.path,
                env=child_environment(workspace.path),
                close_fds=True,
                process_group=0,
            )
        except (OSError, ValueError) as exc:
            raise LocalError(
                f"{name} could not be started: {exc}. Reinstall Kblast.", details=details
            ) from exc
        timed_out = False
        delay = POLL_SECONDS / 16  # short commands are noticed sooner than one full interval
        try:
            while helper.poll() is None:
                expired = timeout is not None and time.monotonic() - start > timeout
                if not helper.stdin.closed and (cancel.cancelled or expired):
                    timed_out = not cancel.cancelled
                    helper.stdin.close()  # end of file is the supervisor's order to stop
                time.sleep(delay)
                delay = min(delay * 2, POLL_SECONDS)
        finally:
            helper.stdin.close()
            status = helper.wait()  # the group is gone and the lease released only now
        if cancel.cancelled:
            raise Cancelled()
        if timed_out:
            raise LocalError(
                f"{name} did not respond within {timeout:g} seconds. "
                "Check this BLAST+ installation.",
                details=details,
            )
        if status == EXIT_CANCELLED:
            raise Cancelled()
        if status != 0:
            text = read_text(stderr).strip() or (
                "macOS may have prevented this executable from running. "
                "Choose a working BLAST+ installation."
            )
            raise LocalError(f"{name} failed (exit {status}). {text}", details=details)
        return CommandResult(time.monotonic() - start, stdout, stderr)
