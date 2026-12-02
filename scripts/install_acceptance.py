"""Start private, re-identified copies of the five staged apps before an install."""

import json
import os
import plistlib
import signal
import subprocess
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import AppKit
import Foundation
from build_apps import APPS, LSREGISTER
from install_local import registrations


def private_environment(home):
    # GUI processes started through LaunchServices may inherit the login environment.
    # Exec each private copy directly, with an empty home and explicit store overrides.
    home.mkdir(mode=0o700)
    folder = {
        "HOME": home, "CFFIXED_USER_HOME": home, "TMPDIR": home / "tmp",
        "XDG_CONFIG_HOME": home / "config", "XDG_CACHE_HOME": home / "cache",
        "KANNOTATE_HOME": home / "Kannotate", "KMATCH_HOME": home / "Kmatch",
        "KMATCH_CACHE": home / "KmatchCache", "KBLAST_LOCAL_HOME": home / "Local",
        "KBIOSUITE_RESOURCES": home / "Resources",
    }
    folder["TMPDIR"].mkdir()
    return {**{key: str(path) for key, path in folder.items()},
            "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}


def verify_signature(app):
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], check=True)


def make_twin(source, target, identifier):
    verify_signature(source)
    subprocess.run(["/usr/bin/ditto", source, target], check=True)
    verify_signature(target)
    plist = target / "Contents/Info.plist"
    info = plistlib.loads(plist.read_bytes())
    if info["CFBundleIdentifier"] != APPS[target.stem] or info["CFBundleExecutable"] != target.stem:
        raise ValueError(f"Unexpected bundle identity for {target.name}")
    info["CFBundleIdentifier"] = identifier
    plist.write_bytes(plistlib.dumps(info))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", identifier,
                    target], check=True)
    verify_signature(target)


def startup(name, evidence):
    if name == "Kblast":
        return ["--smoke-dir", evidence, "--data-dir", evidence / "runs",
                "--local-dir", evidence / "Local"], evidence / "report.json"
    if name in {"Kannotate", "Kmatch"}:
        return ["--bridge-check-dir", evidence], evidence / "bridge.json"
    return (["--smoke-idle"] if name == "KBioSuite" else []), None


def advance_runloop():
    Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
        Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.1)
    )


def read_ready(report, name, env):
    if report is None:
        return True
    if not report.exists():
        return False
    try:
        result = json.loads(report.read_bytes())
    except json.JSONDecodeError:  # Kannotate writes its bridge report directly.
        return False
    if result.get("ok") is not True:
        raise RuntimeError(f"{name} failed its private startup check: {report}")
    expected = {"Kmatch": ("home", "KMATCH_HOME"), "Kannotate": ("runtime", "KANNOTATE_HOME")}
    if name in expected:
        field, variable = expected[name]
        if result.get(field) != env[variable]:
            raise RuntimeError(f"{name} reported the wrong data directory")
    if name == "Kblast" and result.get("eutils_key_configured") is not False:
        raise RuntimeError("Kblast found contact credentials in its private startup check")
    return True


def stop(child, app):
    if app is not None and not app.isTerminated():
        app.terminate()
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=8)
    # Also reap helpers if the main process already exited.
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=4)
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait(timeout=5)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise RuntimeError(f"Private startup process group {child.pid} still exists")


def run_twin(twin, identifier, evidence, env):
    evidence.mkdir()
    args, report = startup(twin.stem, evidence)
    executable = twin / "Contents/MacOS" / twin.stem
    with (evidence / "startup.log").open("xb") as output:
        child = subprocess.Popen([executable, *args], cwd=env["HOME"], env=env,
                                 start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT)
        app = None
        try:
            until = time.monotonic() + 90
            while time.monotonic() < until:
                advance_runloop()
                if child.poll() is not None:
                    raise RuntimeError(f"{twin.name} exited before startup completed: {evidence}")
                running = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(
                    child.pid
                )
                if running is None or not running.isFinishedLaunching():
                    continue
                url = running.bundleURL()
                if url is None or Path(str(url.path())).resolve() != twin.resolve():
                    raise RuntimeError(f"Unexpected running bundle for {twin.name}")
                if running.bundleIdentifier() != identifier:
                    raise RuntimeError(f"Unexpected running identifier for {twin.name}")
                app = running
                if read_ready(report, twin.stem, env):
                    return
            raise RuntimeError(f"Timed out waiting for the private copy of {twin.name}: {evidence}")
        finally:
            stop(child, app)


def unregister_twin(twin, identifier):
    # NSWorkspace can omit apps in .noindex directories while LaunchServices still has
    # their paths. Re-read the same registration database the installer checks at promotion.
    for _ in range(3):
        info = plistlib.loads((twin / "Contents/Info.plist").read_bytes())
        if info["CFBundleIdentifier"] != identifier:
            raise RuntimeError(f"Private bundle identity changed at {twin}")
        subprocess.run([LSREGISTER, "-u", twin], capture_output=True)
        if twin.resolve() not in registrations():
            return
        time.sleep(0.2)
    raise RuntimeError(f"Private app still registered at {twin}")


@contextmanager
def interrupted_startup():
    def interrupt(signum, frame):
        raise InterruptedError(f"Startup verification interrupted by {signal.Signals(signum).name}")
    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def smoke(suite: Path, stage: Path):
    """The caller owns the .noindex stage and retains it if process cleanup fails."""
    if not any(p.name.endswith(".noindex") for p in (stage, *stage.parents)):
        raise ValueError("Private suite verification requires non-indexed staging")
    folder = stage / "startup"
    folder.mkdir(mode=0o700)
    env = private_environment(folder / "home")
    with interrupted_startup():
        for name, identity in APPS.items():
            identifier = f"{identity}.acceptance.{uuid.uuid4().hex}"
            twin = folder / f"{name}.app"
            make_twin(suite / twin.name, twin, identifier)
            try:
                run_twin(twin, identifier, folder / name, env)
            finally:
                unregister_twin(twin, identifier)
    return list(APPS)
