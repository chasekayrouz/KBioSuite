"""The supervisor helper and the command runner: status mapping, cancellation, escalation,
death of the owning process, network denial, the directory alias and the child environment.

Nothing here needs BLAST+: the supervised commands are ``/bin/sh``, ``/bin/sleep`` and two
small Python scripts. The only network peer is a loopback listener owned by the test.
"""

import fcntl
import json
import os
import resource
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from kblast.local import process
from kblast.local.models import (
    LEASE_NAME,
    OWNER_MARKER,
    OWNER_NAME,
    Cancellation,
    Cancelled,
    LocalError,
    new_uuid,
)
from kblast.local.process import CommandRunner, child_environment, supervisor_path
from kblast.local.workspace import Workspace

from . import synthetic

HERE = Path(__file__).resolve().parent
CHILD = HERE / "process_child.py"
HARNESS = HERE / "process_harness.py"
SH = Path("/bin/sh")
# Ignores TERM, as does the grandchild it starts; reports "leader grandchild" in $1.
RESISTANT = (
    "trap '' TERM; /bin/sleep 300 & "
    'echo "$$ $!" > "$1.partial"; mv "$1.partial" "$1"; wait'
)
# Stops on TERM; reports its process id in $1.
OBEDIENT = 'echo $$ > "$1.partial"; mv "$1.partial" "$1"; exec /bin/sleep 300'
ALLOWED = {
    "PATH", "HOME", "TMPDIR", "LANG", "BLAST_USAGE_REPORT", "NCBI_DONT_USE_NCBIRC",
    "NCBI_DONT_USE_LOCAL_CONFIG", "LC_ALL", "BLASTDB",
}


def wait_for(condition, timeout=5.0, what="condition"):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


def alive(pid: int) -> bool:
    """Include zombies so disappearance also verifies that children have been reaped."""
    state = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state)


def gone(*pids: int) -> bool:
    return not any(alive(pid) for pid in pids)


def pids_in(report: Path) -> list[int]:
    wait_for(report.exists, what=f"{report.name}")
    return [int(value) for value in report.read_text().split()]


def cancel_when(token: Cancellation, condition, times: int = 1) -> threading.Thread:
    def body():
        wait_for(condition, timeout=10)
        for _ in range(times):
            token.cancel()

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def runner(supervisor) -> CommandRunner:
    return CommandRunner(supervisor)


@pytest.fixture
def workspace(local_home):
    # The Local root always holds a space; this one also holds quotes and non-ASCII text.
    with Workspace(local_home / "Jobs é") as owned:
        yield owned


def helper(supervisor, directory: Path, *command, **options) -> subprocess.Popen:
    """The helper itself, started the way the runner starts it but without the runner."""
    (directory / LEASE_NAME).touch()
    arguments = [supervisor, directory / LEASE_NAME, directory / "out", directory / "err"]
    options.setdefault("stdin", subprocess.PIPE)
    options.setdefault("stderr", subprocess.PIPE)
    return subprocess.Popen([*map(str, arguments), *map(str, command)], **options)


# ----------------------------------------------------------------------- locating it


def test_supervisor_lookup_prefers_the_variable_then_the_application_then_the_checkout(
    tmp_path, monkeypatch, supervisor
):
    chosen = tmp_path / "chosen-helper"
    chosen.write_text("#!/bin/sh\n")
    chosen.chmod(0o755)
    assert supervisor_path({process.SUPERVISOR_ENV: str(chosen)}) == chosen
    # A set variable is used exclusively: a wrong value never falls through to another helper.
    assert supervisor_path({process.SUPERVISOR_ENV: str(tmp_path / "absent")}) is None
    chosen.chmod(0o644)
    assert supervisor_path({process.SUPERVISOR_ENV: str(chosen)}) is None
    checkout = Path(process.__file__).resolve().parents[3] / process.DEVELOPMENT_SUPERVISOR
    assert supervisor_path({}) == (checkout if checkout.is_file() else None)
    assert supervisor_path({process.SUPERVISOR_ENV: ""}) is None
    # A frozen application looks only beside its own executable.
    bundle = tmp_path / "frozen" / "Contents" / "MacOS"
    bundle.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(bundle / "Kblast"))
    assert supervisor_path({}) is None
    (bundle / process.SUPERVISOR_NAME).write_bytes(Path(supervisor).read_bytes())
    (bundle / process.SUPERVISOR_NAME).chmod(0o755)
    assert supervisor_path({}) == bundle / process.SUPERVISOR_NAME
    monkeypatch.setenv(process.SUPERVISOR_ENV, str(supervisor))
    assert CommandRunner().supervisor == bundle / process.SUPERVISOR_NAME


def test_without_the_helper_nothing_runs(tmp_path, local_home, monkeypatch):
    marker = tmp_path / "ran"
    monkeypatch.setenv(process.SUPERVISOR_ENV, str(tmp_path / "absent"))
    not_executable = tmp_path / "helper"
    not_executable.write_text("#!/bin/sh\n")
    with Workspace(local_home / "Jobs") as workspace:
        for runner in (CommandRunner(), CommandRunner(not_executable)):
            assert not runner.available
            with pytest.raises(LocalError) as error:
                runner.run(
                    Path("/usr/bin/touch"), [str(marker)], workspace=workspace,
                    cancel=Cancellation(),
                )
            assert error.value.message == process.SUPERVISOR_MISSING
    assert not marker.exists()


# ------------------------------------------------------------------- status and output


def test_success_captures_output_in_workspace_files(runner, workspace, tmp_path):
    result = runner.run(
        SH, ["-c", "printf 'to out'; printf 'to err' >&2"], workspace=workspace,
        cancel=Cancellation(),
    )
    assert result.stdout.read_text() == "to out" and result.stderr.read_text() == "to err"
    assert result.stdout.parent == result.stderr.parent == workspace.path
    assert result.stdout.name.startswith("stdout-") and result.stderr.name.startswith("stderr-")
    assert 0 < result.seconds < 5
    assert os.stat(result.stdout).st_mode & 0o777 == 0o600
    chosen = tmp_path / "chosen output.txt"
    result = runner.run(SH, ["-c", "echo chosen"], workspace=workspace, cancel=Cancellation(),
                        output=chosen)
    assert result.stdout == chosen and chosen.read_text() == "chosen\n"
    # The command reads /dev/null, never the lifetime pipe, and starts in the workspace.
    result = runner.run(SH, ["-c", "cat; pwd -P"], workspace=workspace, cancel=Cancellation())
    assert result.stdout.read_text().strip() == os.path.realpath(workspace.path)


def test_arguments_reach_the_command_unchanged_and_without_a_shell(runner, workspace):
    values = ["two words", 'a"quote', "$HOME; echo injected", "naïve ü", "", "-out", "*"]
    result = runner.run(
        SH, ["-c", 'printf "%s\\n" "$@"', "name", *values], workspace=workspace,
        cancel=Cancellation(),
    )
    assert result.stdout.read_text() == "".join(value + "\n" for value in values)


def test_failures_report_the_status_and_bounded_standard_error(runner, workspace):
    with pytest.raises(LocalError) as error:
        runner.run(
            SH, ["-c", "echo 'no such database' >&2; exit 3", "name", "an argument"],
            workspace=workspace, cancel=Cancellation(),
        )
    assert error.value.message == "sh failed (exit 3). no such database"
    assert "'an argument'" in error.value.details and error.value.details.startswith("/bin/sh -c")
    with pytest.raises(LocalError) as error:
        runner.run(SH, ["-c", "exit 9"], workspace=workspace, cancel=Cancellation())
    assert error.value.message == (
        "sh failed (exit 9). macOS may have prevented this executable from running. "
        "Choose a working BLAST+ installation."
    )
    flood = "i=0; while [ $i -lt 4000 ]; do echo 0123456789012345678901234567890123456789 >&2; "
    with pytest.raises(LocalError) as error:
        runner.run(SH, ["-c", flood + "i=$((i+1)); done; exit 1"], workspace=workspace,
                   cancel=Cancellation())
    assert 16_000 < len(error.value.message) < 16_500
    # A command killed by a signal reports 128 + the signal number.
    with pytest.raises(LocalError, match=r"sh failed \(exit 137\)"):
        runner.run(SH, ["-c", "kill -KILL $$"], workspace=workspace, cancel=Cancellation())
    with pytest.raises(LocalError, match=r"absent-tool failed \(exit 127\)\. execv: No such file"):
        runner.run(Path("/nonexistent/absent-tool"), [], workspace=workspace, cancel=Cancellation())
    with pytest.raises(LocalError, match="relative path"):
        runner.run(Path("bin/sh"), [], workspace=workspace, cancel=Cancellation())
    with pytest.raises(LocalError, match="could not be started"):
        runner.run(SH, ["-c", "a\0b"], workspace=workspace, cancel=Cancellation())


def test_a_cancelled_token_starts_nothing(runner, workspace, tmp_path):
    token = Cancellation()
    token.cancel()
    with pytest.raises(Cancelled):
        runner.run(Path("/usr/bin/touch"), [str(tmp_path / "ran")], workspace=workspace,
                   cancel=token)
    assert not (tmp_path / "ran").exists() and not list(workspace.path.glob("std*"))


# ------------------------------------------------------------- timeout and cancellation


def test_timeout_stops_the_command_and_names_the_tool(runner, workspace, tmp_path):
    report = tmp_path / "pid"
    started = time.monotonic()
    with pytest.raises(LocalError) as error:
        runner.run(SH, ["-c", OBEDIENT, "name", str(report)], workspace=workspace,
                   cancel=Cancellation(), timeout=0.4)
    assert error.value.message == (
        "sh did not respond within 0.4 seconds. Check this BLAST+ installation."
    )
    assert 0.4 <= time.monotonic() - started < 3
    wait_for(lambda: gone(*pids_in(report)), what="the timed-out command to stop")
    # A whole number of seconds is written without a fraction, as in the probe message.
    with pytest.raises(LocalError, match="sleep did not respond within 1 seconds"):
        runner.run(Path("/bin/sleep"), ["300"], workspace=workspace, cancel=Cancellation(),
                   timeout=1.0)


def test_cancel_during_a_run_stops_the_command(runner, workspace, tmp_path):
    report, token = tmp_path / "pid", Cancellation()
    cancel_when(token, report.exists)
    started = time.monotonic()
    with pytest.raises(Cancelled):
        runner.run(SH, ["-c", OBEDIENT, "name", str(report)], workspace=workspace, cancel=token)
    # An obedient command ends on TERM, well inside the 750 ms grace period.
    assert time.monotonic() - started < 3
    wait_for(lambda: gone(*pids_in(report)), what="the cancelled command to stop")


def test_a_cancellation_that_arrives_with_a_timeout_is_a_cancellation(runner, workspace):
    token = Cancellation()
    # The supervisor sends TERM at the timeout. Cancel as the tool acknowledges it.
    report = workspace.path / "terminating"
    cancel_when(token, report.exists)
    with pytest.raises(Cancelled):
        runner.run(SH, ["-c", 'trap \'touch "$1"\' TERM; while :; do /bin/sleep 1; done',
                        "sh", str(report)],
                   workspace=workspace, cancel=token, timeout=0.4)


def test_helper_termination_is_reported_as_cancellation(runner, workspace):
    with pytest.raises(Cancelled):
        runner.run(SH, ["-c", 'kill -TERM "$PPID"; exec /bin/sleep 30'],
                   workspace=workspace, cancel=Cancellation())


def test_repeated_cancel_of_a_term_resistant_command_escalates_to_kill(
    runner, workspace, tmp_path
):
    report, token = tmp_path / "pids", Cancellation()
    cancel_when(token, report.exists, times=3)
    started = time.monotonic()
    with pytest.raises(Cancelled):
        runner.run(SH, ["-c", RESISTANT, "name", str(report)], workspace=workspace, cancel=token)
    elapsed = time.monotonic() - started
    token.cancel()  # and once more afterwards
    # TERM is ignored, so the run ends only after the grace period, by KILL.
    assert 0.7 < elapsed < 4
    leader, grandchild = pids_in(report)
    wait_for(lambda: gone(leader, grandchild), what="the resistant group to be killed")


def test_cancel_immediately_after_launch(runner, workspace, tmp_path):
    class AfterLaunch(Cancellation):
        """Passes the check made before the launch and is cancelled from then on."""

        def check(self):
            self.cancel()

    for attempt in range(5):
        report = tmp_path / f"pid-{attempt}"
        started = time.monotonic()
        with pytest.raises(Cancelled):
            runner.run(SH, ["-c", OBEDIENT, "name", str(report)], workspace=workspace,
                       cancel=AfterLaunch())
        assert time.monotonic() - started < 3
        # Whether or not the command got as far as reporting itself, it is not running.
        time.sleep(0.05)
        if report.exists():
            wait_for(lambda report=report: gone(*pids_in(report)), what="the command to stop")
        assert not (tmp_path / f"pid-{attempt}.partial").exists() or not report.exists()


def test_grandchildren_die_with_the_group_even_after_the_leader_exits(
    runner, workspace, tmp_path
):
    report = tmp_path / "pid"
    # The leader succeeds at once and leaves a background grandchild behind.
    result = runner.run(
        SH, ["-c", '/bin/sleep 300 & echo $! > "$1"; echo finished', "name", str(report)],
        workspace=workspace, cancel=Cancellation(),
    )
    assert result.stdout.read_text() == "finished\n"
    wait_for(lambda: gone(*pids_in(report)), timeout=2, what="the orphan to be stopped")
    # A cancelled command with several descendants loses all of them.
    reports = [tmp_path / f"deep-{index}" for index in range(3)]
    script = " ".join(f'(/bin/sleep 300 & echo $! > "${index + 1}"; wait) &' for index in range(3))
    token = Cancellation()
    cancel_when(token, lambda: all(path.exists() for path in reports))
    with pytest.raises(Cancelled):
        runner.run(SH, ["-c", script + " wait", "name", *map(str, reports)],
                   workspace=workspace, cancel=token)
    descendants = [pids_in(path)[0] for path in reports]
    wait_for(lambda: gone(*descendants), timeout=2, what="every descendant to stop")


def test_an_unrelated_process_with_the_same_name_survives(runner, workspace, tmp_path):
    unrelated = subprocess.Popen(["/bin/sleep", "300"])
    try:
        token = Cancellation()
        threading.Timer(0.2, token.cancel).start()
        with pytest.raises(Cancelled):
            runner.run(Path("/bin/sleep"), ["300"], workspace=workspace, cancel=token)
        with pytest.raises(LocalError, match="did not respond"):
            runner.run(Path("/bin/sleep"), ["300"], workspace=workspace, cancel=Cancellation(),
                       timeout=0.2)
        time.sleep(0.2)
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


# ------------------------------------------------------------- death of the owning process


def test_killing_the_owner_stops_the_group_removes_the_alias_and_frees_the_lease(
    supervisor, tmp_path
):
    root = tmp_path / "Application Support" / "Kblast é" / "Local"
    report = tmp_path / "pids"
    environment = {**os.environ, process.SUPERVISOR_ENV: str(supervisor)}
    owner = subprocess.Popen(
        [sys.executable, str(HARNESS), "supervise", str(root), str(report)], env=environment
    )
    unrelated = subprocess.Popen(["/bin/sleep", "300"])
    try:
        wait_for(report.exists, timeout=15, what="the supervised command to report")
        helper_pid, leader, grandchild, alias = report.read_text().split()
        pids = [int(helper_pid), int(leader), int(grandchild)]
        workspace = Path(report.with_name("pids.workspace").read_text())
        assert all(alive(pid) for pid in pids)
        assert Path(alias, "data").is_symlink() and " " not in alias
        # While the owner lives its workspace is busy for every other process.
        assert Workspace.recover(root / "Jobs") == [workspace.name] and workspace.is_dir()
        started = time.monotonic()
        owner.kill()
        owner.wait()
        wait_for(lambda: gone(*pids), timeout=4, what="the supervised group to stop")
        stopped = time.monotonic() - started
        wait_for(lambda: not os.path.lexists(alias), timeout=2, what="the alias to be removed")
        assert unrelated.poll() is None
        # Nothing holds the lease any more, so recovery may now remove the workspace.
        wait_for(lambda: Workspace.recover(root / "Jobs") == [], timeout=2, what="the lease")
        assert not workspace.exists() and list((root / "Jobs").iterdir()) == []
        assert stopped < 4
    finally:
        for stray in (owner, unrelated):
            stray.kill()
            stray.wait()


def test_a_supervisor_keeps_the_workspace_busy_until_its_group_is_gone(supervisor, tmp_path):
    parent = tmp_path / "Jobs"
    directory = parent / new_uuid()
    directory.mkdir(parents=True)
    (directory / OWNER_NAME).write_text(OWNER_MARKER)
    report = tmp_path / "pids"
    # No Workspace object holds this lease: only the helper does.
    running = helper(supervisor, directory, SH, "-c", RESISTANT, "name", report)
    try:
        leader, grandchild = pids_in(report)
        assert Workspace.recover(parent) == [directory.name] and directory.is_dir()
        running.stdin.close()
        assert running.wait(timeout=10) == process.EXIT_CANCELLED
        # The helper has exited: no member of its group can still run, and the lease is free.
        wait_for(lambda: gone(leader, grandchild), timeout=1, what="the group to be gone")
        assert Workspace.recover(parent) == [] and not directory.exists()
    finally:
        running.stdin.close()
        running.wait(timeout=10)


# -------------------------------------------------------------------- network denial


def test_a_supervised_command_cannot_reach_a_loopback_listener(runner, workspace):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(0.5)
        port = str(listener.getsockname()[1])
        with pytest.raises(LocalError) as error:
            runner.run(Path(sys.executable), [str(CHILD), "connect", port], workspace=workspace,
                       cancel=Cancellation())
        assert "failed (exit 7)" in error.value.message
        assert "PermissionError" in error.value.message
        with pytest.raises(TimeoutError):
            listener.accept()
        # Control: the same command outside the helper reaches the listener.
        control = subprocess.run(
            [sys.executable, str(CHILD), "connect", port], capture_output=True, text=True,
            check=False, timeout=20,
        )
        assert control.returncode == 0 and control.stdout.strip() == "connected"
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(2)
            assert connection.recv(16) == b"hello"


# ------------------------------------------------------------------- directory alias


def test_directory_alias_gives_a_private_cwd_without_white_space(runner, workspace):
    target = workspace.path / "Subject with spaces, \"quotes\" and é"
    target.mkdir()
    script = (
        'pwd > data/alias-location; printf "%s\\n" "$@" > data/arguments; '
        "/usr/bin/stat -f %Lp . > data/mode; /usr/bin/readlink data > data/link; "
        "ls > data/listing; mkdir scratch; touch scratch/output; ln -s ../data scratch/link"
    )
    runner.run(
        SH, ["-c", script, "fixture", "two words", 'a"quote', "-out", "data/db"],
        workspace=workspace, cancel=Cancellation(), directory_alias=target,
    )
    assert (target / "arguments").read_text() == 'two words\na"quote\n-out\ndata/db\n'
    alias = (target / "alias-location").read_text().strip()
    assert "/kblast-command-" in alias and not any(character.isspace() for character in alias)
    assert alias.isascii() and '"' not in alias
    assert (target / "mode").read_text().strip() == "700"
    assert (target / "link").read_text().strip() == str(target)
    assert (target / "listing").read_text().split() == ["data"]
    assert not os.path.lexists(alias)
    assert target.is_dir()  # only the link was removed, never what it points to


def test_directory_alias_is_removed_after_failure_cancellation_and_timeout(
    runner, workspace, tmp_path
):
    target = workspace.path / "Subject with spaces"
    target.mkdir()
    location = target / "alias-location"

    def alias() -> str:
        return location.read_text().strip()

    with pytest.raises(LocalError, match=r"exit 4"):
        runner.run(SH, ["-c", "pwd > data/alias-location; exit 4"], workspace=workspace,
                   cancel=Cancellation(), directory_alias=target)
    assert alias() and not os.path.lexists(alias())
    resistant = "pwd > data/alias-location.partial; mv data/alias-location.partial "
    resistant += "data/alias-location; trap '' TERM; /bin/sleep 300 & wait"
    for options in ({"timeout": None}, {"timeout": 0.5}):
        location.unlink()
        token = Cancellation()
        if options["timeout"] is None:
            cancel_when(token, location.exists)
        with pytest.raises(Cancelled if options["timeout"] is None else LocalError):
            runner.run(SH, ["-c", resistant], workspace=workspace, cancel=token,
                       directory_alias=target, **options)
        assert alias() and not os.path.lexists(alias())
    assert sorted(path.name for path in target.iterdir()) == ["alias-location"]
    with pytest.raises(LocalError, match="relative path"):
        runner.run(SH, ["-c", "true"], workspace=workspace, cancel=Cancellation(),
                   directory_alias=Path("relative"))


# ------------------------------------------------------------------ child environment


def test_child_environment_is_an_allow_list():
    parent = {
        "PATH": "/usr/bin:/bin", "HOME": "/home", "TMPDIR": "/tmp/x", "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8", "BLASTDB": "/elsewhere", "BLAST_USAGE_REPORT": "true",
        "NCBI_API_KEY": "secret", "NCBI_EMAIL": "someone@example.org", "HTTPS_PROXY": "proxy",
        "DYLD_INSERT_LIBRARIES": "/x.dylib", "PYTHONPATH": "/p", "USER": "someone",
    }
    assert child_environment(Path("/work space"), parent) == {
        "PATH": "/usr/bin:/bin", "HOME": "/home", "TMPDIR": "/tmp/x", "LANG": "en_US.UTF-8",
        "BLAST_USAGE_REPORT": "false", "NCBI_DONT_USE_NCBIRC": "1",
        "NCBI_DONT_USE_LOCAL_CONFIG": "1", "LC_ALL": "C", "BLASTDB": "/work space",
    }
    assert child_environment(Path("/w"), {}) == {
        "BLAST_USAGE_REPORT": "false", "NCBI_DONT_USE_NCBIRC": "1",
        "NCBI_DONT_USE_LOCAL_CONFIG": "1", "LC_ALL": "C", "BLASTDB": "/w",
    }


def test_a_supervised_command_sees_only_the_allow_listed_environment(
    runner, workspace, monkeypatch
):
    leaks = {
        "NCBI_API_KEY": "secret-key", "NCBI_EMAIL": "someone@example.org",
        "HTTP_PROXY": "http://proxy.invalid:1", "HTTPS_PROXY": "http://proxy.invalid:1",
        "https_proxy": "http://proxy.invalid:1", "ALL_PROXY": "socks5://proxy.invalid:1",
        "DYLD_LIBRARY_PATH": "/nonexistent/lib", "DYLD_FALLBACK_LIBRARY_PATH": "/nonexistent",
        "BLASTDB": "/elsewhere", "BLAST_USAGE_REPORT": "true", "LC_ALL": "en_US.UTF-8",
        "KBLAST_LOCAL_SECRET": "x",
    }
    for name, value in leaks.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    result = runner.run(Path("/usr/bin/env"), [], workspace=workspace, cancel=Cancellation())
    seen = dict(line.split("=", 1) for line in result.stdout.read_text().splitlines())
    assert set(seen) <= ALLOWED and {"PATH", "HOME", "LANG"} <= set(seen)
    assert seen["BLASTDB"] == str(workspace.path) and seen["LC_ALL"] == "C"
    assert seen["BLAST_USAGE_REPORT"] == "false" and seen["LANG"] == "en_US.UTF-8"
    assert seen["NCBI_DONT_USE_NCBIRC"] == seen["NCBI_DONT_USE_LOCAL_CONFIG"] == "1"
    # /usr/bin/env is a protected binary from which macOS removes DYLD_* by itself; an
    # ordinary interpreter shows that the runner removed them.
    result = runner.run(Path(sys.executable), [str(CHILD), "environment"], workspace=workspace,
                        cancel=Cancellation())
    seen = json.loads(result.stdout.read_text())
    assert not set(seen) & (set(leaks) - ALLOWED)
    assert not [name for name in seen if name.startswith(("DYLD_", "NCBI_API", "KBLAST_"))]
    assert seen["BLASTDB"] == str(workspace.path) and seen["LC_ALL"] == "C"


# -------------------------------------------------------------- the helper's own contract


def test_helper_rejects_bad_usage_before_starting_anything(supervisor, tmp_path):
    marker = tmp_path / "ran"
    touch = ["/usr/bin/touch", marker]
    for command in ([], ["relative/tool"], ["--directory-alias", tmp_path], ["--directory-alias"],
                    ["--directory-alias", "relative", *touch]):
        started = helper(supervisor, tmp_path, *command)
        _, message = started.communicate(timeout=10)
        assert started.returncode == 64 and b"Usage: kblast-supervisor" in message
    lease = tmp_path / LEASE_NAME
    arguments = [str(supervisor), str(lease), str(tmp_path / "out"), str(tmp_path / "err")]
    assert subprocess.run(arguments, stdin=subprocess.PIPE, check=False).returncode == 64
    # Without a lifetime pipe there would be no way to stop the command.
    closed = subprocess.run(
        ["/bin/sh", "-c", 'exec "$@" <&-', "name", *arguments, *map(str, touch)], check=False
    )
    assert closed.returncode == 64
    assert not marker.exists()


def test_helper_fails_closed_on_lease_and_output_problems(supervisor, tmp_path):
    marker = tmp_path / "ran"
    touch = ["/usr/bin/touch", str(marker)]
    lease, out, err = tmp_path / LEASE_NAME, tmp_path / "out", tmp_path / "err"

    def status(lease=lease, out=out, err=err) -> int:
        finished = subprocess.run(
            [str(supervisor), str(lease), str(out), str(err), *touch], stdin=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=10,
        )
        return finished.returncode

    assert status() == 74  # no lease file
    lease.touch()
    outside = tmp_path / "outside"
    outside.write_text("original")
    link = tmp_path / "link"
    link.symlink_to(outside)
    assert status(lease=link) == 74 and status(out=link) == 74 and status(err=link) == 74
    assert status(out=tmp_path / "missing" / "out") == 74
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    assert status(lease=pipe) == status(out=pipe) == 74
    assert outside.read_text() == "original"
    # An exclusive holder is recovery removing the workspace: refuse at once, never wait.
    descriptor = os.open(lease, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        started = time.monotonic()
        assert status() == 74 and time.monotonic() - started < 3
    finally:
        os.close(descriptor)
    assert not marker.exists()
    # Standard input at end of file is a cancellation that precedes the launch or follows it
    # at once; either way the status says so.
    finished = subprocess.run(
        [str(supervisor), str(lease), str(out), str(err), "/bin/sleep", "300"],
        stdin=subprocess.DEVNULL, check=False, timeout=10,
    )
    assert finished.returncode == process.EXIT_CANCELLED


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT])
def test_a_termination_signal_to_the_helper_stops_its_group(supervisor, tmp_path, stop):
    report = tmp_path / "pids"
    running = helper(supervisor, tmp_path, SH, "-c", RESISTANT, "name", report)
    try:
        leader, grandchild = pids_in(report)
        running.send_signal(stop)
        assert running.wait(timeout=10) == process.EXIT_CANCELLED
        wait_for(lambda: gone(leader, grandchild), timeout=1, what="the group to be gone")
    finally:
        running.stdin.close()
        running.wait(timeout=10)


def test_a_blocked_signal_mask_and_stray_descriptors_do_not_reach_the_command(
    supervisor, tmp_path
):
    reading, writing = os.pipe()
    limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    minimum = 4097 if limit == resource.RLIM_INFINITY else min(4097, limit // 2)
    high = fcntl.fcntl(reading, fcntl.F_DUPFD, minimum)
    try:
        # The helper is started with TERM blocked and an extra open descriptor.
        started = helper(
            supervisor, tmp_path, sys.executable, CHILD, "descriptor", high,
            pass_fds=[high],
            preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM]),
        )
        assert started.wait(timeout=20) == 0
        assert (tmp_path / "out").read_text().strip() == "closed"
        report = tmp_path / "pid"
        running = helper(
            supervisor, tmp_path, SH, "-c", OBEDIENT, "name", report,
            preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM]),
        )
        (leader,) = pids_in(report)
        running.send_signal(signal.SIGTERM)
        assert running.wait(timeout=10) == process.EXIT_CANCELLED
        wait_for(lambda: gone(leader), timeout=1, what="the command to stop on TERM")
    finally:
        os.close(high)
        os.close(reading)
        os.close(writing)


def test_exit_status_passes_through_the_helper(supervisor, tmp_path):
    for script, expected in (("exit 0", 0), ("exit 1", 1), ("exit 77", 77),
                             ("kill -TERM $$", 143)):
        started = helper(supervisor, tmp_path, SH, "-c", script)
        assert started.wait(timeout=10) == expected, script
        started.stdin.close()
    started = helper(supervisor, tmp_path, "/nonexistent/tool")
    assert started.wait(timeout=10) == 127
    assert "execv" in (tmp_path / "err").read_text()


# ------------------------------------------------------------------------ real BLAST+


def test_real_makeblastdb_needs_the_alias_and_blastp_runs_offline(blast_bin, runner, workspace):
    dataset = workspace.path / "Saved database with spaces and \"quotes\""
    dataset.mkdir()
    protein = synthetic.random_protein(120, 7)
    (dataset / "sequences.fa").write_text(f">kb1\n{protein}\n")
    options = ["-dbtype", "prot", "-parse_seqids", "-title", "Kblast managed database"]
    # The reason for the alias: makeblastdb splits -in and -out at white space.
    with pytest.raises(LocalError, match=r"makeblastdb failed \(exit 1\)"):
        runner.run(
            blast_bin / "makeblastdb",
            ["-in", str(dataset / "sequences.fa"), "-out", str(dataset / "db"), *options],
            workspace=workspace, cancel=Cancellation(),
        )
    assert not list(dataset.glob("db.*"))
    runner.run(
        blast_bin / "makeblastdb", ["-in", "data/sequences.fa", "-out", "data/db", *options],
        workspace=workspace, cancel=Cancellation(), directory_alias=dataset,
    )
    for suffix in ("pin", "phr", "psq"):
        assert (dataset / f"db.{suffix}").stat().st_size > 0
    # A search reaches the database through a relative link, from the workspace.
    (workspace.path / "subject-db").symlink_to(dataset, target_is_directory=True)
    (workspace.path / "query.fa").write_text(f">kb1\n{protein}\n")
    result = runner.run(
        blast_bin / "blastp",
        ["-query", "query.fa", "-db", "subject-db/db", "-outfmt", "6 qseqid sseqid pident length"],
        workspace=workspace, cancel=Cancellation(),
    )
    assert result.stdout.read_text() == "kb1\tkb1\t100.000\t120\n"
    assert result.stderr.read_text() == ""
