"""A stand-in for the Kblast process, run by the process and workspace tests in a separate
interpreter so that it can be killed without warning::

    python process_harness.py supervise ROOT REPORT
    python process_harness.py crash-export ROOT DESTINATION
    python process_harness.py recover PARENT

``supervise`` opens a workspace below ``ROOT/Jobs`` and runs one supervised command that
ignores TERM, starts a grandchild that ignores it too, and reports ``supervisor leader
grandchild directory`` in ``REPORT``; it then waits until it is killed. ``crash-export``
kills itself in the middle of an export. ``recover`` prints the busy workspaces as JSON.
"""

import json
import os
import signal
import sys
from pathlib import Path

from kblast.local.models import Cancellation
from kblast.local.process import CommandRunner
from kblast.local.workspace import Workspace, atomic_export

RESISTANT = (
    "trap '' TERM; /bin/sleep 300 & "
    'echo "$PPID $$ $! $(pwd)" > "$1.partial"; mv "$1.partial" "$1"; wait'
)


def supervise(root: Path, report: Path) -> None:
    workspace = Workspace(root / "Jobs")
    target = workspace.path / "Subject with spaces"
    target.mkdir()
    (report.with_name(report.name + ".workspace")).write_text(str(workspace.path))
    CommandRunner().run(
        Path("/bin/sh"), ["-c", RESISTANT, "resistant", str(report)],
        workspace=workspace, cancel=Cancellation(), directory_alias=target,
    )


def crash_export(root: Path, destination: Path) -> None:
    def producer(partial: Path) -> None:
        partial.write_text("incomplete")
        os.kill(os.getpid(), signal.SIGKILL)

    atomic_export(destination, Workspace(root / "Jobs"), Cancellation(), producer)


def main(argv: list[str]) -> int:
    command, *paths = argv
    if command == "supervise":
        supervise(Path(paths[0]), Path(paths[1]))
    elif command == "crash-export":
        crash_export(Path(paths[0]), Path(paths[1]))
    elif command == "recover":
        print(json.dumps(Workspace.recover(Path(paths[0]))))
    else:
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
